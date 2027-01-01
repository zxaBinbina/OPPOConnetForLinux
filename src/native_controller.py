"""Qt Quick controller for the original-style Linux desktop interface."""
from pathlib import Path, PurePosixPath
import hashlib
import json
import os
import socket
import subprocess
import sys
import time

from PySide6.QtCore import QObject, Property, QProcess, QProcessEnvironment, QRect, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtNetwork import QLocalSocket

from native_backend import (
    NativePaths,
    PROJECT_ROOT,
    PHONE_ROOT,
    FILE_CATEGORIES,
    PHONE_INBOX,
    detect_interfaces,
    edit_upload_command,
    file_command,
    file_list_request,
    normalize_file_response,
    send_control,
)
from oppo_account import (
    AccountSessionStore,
    DOMESTIC_NOTES_URL,
    build_login_host_html,
    parse_logon_callback,
)
from notes_client import build_bridge_script
from account_bridge import AccountBridge
from remote_control import detect_remote_control_status, open_krdp_settings, set_krdp_running
from remote_bridge import RemoteBridge



def value_property(name, kind, signal):
    return Property(kind, lambda self: self.data[name], notify=signal)


class NativeController(QObject):
    connectionChanged = Signal()
    filesChanged = Signal()
    recentChanged = Signal()
    transfersChanged = Signal()
    editsChanged = Signal()
    notificationsChanged = Signal()
    preferencesChanged = Signal()
    accountChanged = Signal()
    screenChanged = Signal()
    remoteChanged = Signal()
    logsChanged = Signal()
    toast = Signal(str)
    navigate = Signal(str)
    showWindow = Signal()
    trayRequested = Signal(QRect, QRect)
    exitRequested = Signal()
    accountLoginRequested = Signal()
    accountLoginFinished = Signal()

    connected = value_property("connected", bool, connectionChanged)
    hasPaired = value_property("hasPaired", bool, connectionChanged)
    running = value_property("running", bool, connectionChanged)
    fileReady = value_property("fileReady", bool, connectionChanged)
    deviceName = value_property("deviceName", str, connectionChanged)
    devices = value_property("devices", "QVariantList", connectionChanged)
    downloadsPath = Property(str, lambda self: str(self.paths.downloads), constant=True)
    uiSettingsUrl = Property(QUrl, lambda self: QUrl.fromLocalFile(str(self.paths.config / "ui.ini")), constant=True)
    peer = value_property("peer", str, connectionChanged)
    computerName = value_property("computerName", str, connectionChanged)
    networkName = value_property("networkName", str, connectionChanged)
    qrUrl = value_property("qrUrl", str, connectionChanged)
    status = value_property("status", str, connectionChanged)
    transfers = value_property("transfers", "QVariantList", transfersChanged)
    files = value_property("files", "QVariantList", filesChanged)
    recentFiles = value_property("recentFiles", "QVariantList", recentChanged)
    recentHint = value_property("recentHint", str, recentChanged)
    remotePath = value_property("remotePath", str, filesChanged)
    loading = value_property("loading", bool, filesChanged)
    fileCategory = value_property("fileCategory", int, filesChanged)
    albumName = value_property("albumName", str, filesChanged)
    fileSort = value_property("fileSort", int, filesChanged)
    pageNumber = value_property("pageNumber", int, filesChanged)
    hasNextPage = value_property("hasNextPage", bool, filesChanged)
    fileHint = value_property("fileHint", str, filesChanged)
    watchedEditCount = value_property("watchedEditCount", int, editsChanged)
    watchedEditLabel = value_property("watchedEditLabel", str, editsChanged)
    notifications = value_property("notifications", "QVariantList", notificationsChanged)
    clipboardOn = value_property("clipboardOn", bool, preferencesChanged)
    notificationsOn = value_property("notificationsOn", bool, preferencesChanged)
    hideDetails = value_property("hideDetails", bool, preferencesChanged)
    autoConnect = value_property("autoConnect", bool, preferencesChanged)
    autoConnectHint = value_property("autoConnectHint", str, preferencesChanged)
    accountLoggedIn = value_property("accountLoggedIn", bool, accountChanged)
    accountName = value_property("accountName", str, accountChanged)
    accountAvatar = value_property("accountAvatar", str, accountChanged)
    accountCountry = value_property("accountCountry", str, accountChanged)
    accountBrand = value_property("accountBrand", str, accountChanged)
    accountBusy = value_property("accountBusy", bool, accountChanged)
    accountMessage = value_property("accountMessage", str, accountChanged)
    notesUrl = Property(str, lambda _self: DOMESTIC_NOTES_URL, constant=True)
    notesProfilePath = Property(str, lambda self: str(self.paths.config / "notes-web-profile"), constant=True)
    notesBridge = Property(QObject, lambda self: self._notes_bridge, constant=True)
    castActive = value_property("castActive", bool, screenChanged)
    expandActive = value_property("expandActive", bool, screenChanged)
    expandMode = value_property("expandMode", int, screenChanged)
    audioMode = value_property("audioMode", str, screenChanged)
    qualityMode = value_property("qualityMode", str, screenChanged)
    frameRate = value_property("frameRate", int, screenChanged)
    krdpActive = value_property("krdpActive", bool, remoteChanged)
    rdpAddress = value_property("rdpAddress", str, remoteChanged)
    remoteEnabled = value_property("remoteEnabled", bool, remoteChanged)
    remoteBusy = value_property("remoteBusy", bool, remoteChanged)
    remoteReady = value_property("remoteReady", bool, remoteChanged)
    remoteActive = value_property("remoteActive", bool, remoteChanged)
    remoteStatus = value_property("remoteStatus", str, remoteChanged)
    remoteMessage = value_property("remoteMessage", str, remoteChanged)
    remoteDeviceCode = value_property("remoteDeviceCode", str, remoteChanged)
    remotePassword = value_property("remotePassword", str, remoteChanged)
    remoteAllowPassword = value_property("remoteAllowPassword", bool, remoteChanged)
    remoteLockAfterEnd = value_property("remoteLockAfterEnd", bool, remoteChanged)
    remotePeer = value_property("remotePeer", str, remoteChanged)
    remoteHistory = value_property("remoteHistory", "QVariantList", remoteChanged)
    logs = value_property("logs", str, logsChanged)

    def __init__(self, paths: NativePaths, *, attach=False, parent=None):
        super().__init__(parent)
        self.paths = paths
        self.attach = attach
        self.account_store = AccountSessionStore(paths.config)
        self._notes_bridge = AccountBridge(self.account_store, self._sync_account_state, self)
        self._notes_bridge.statusMessage.connect(self.toast.emit)
        self._notes_bridge.statusMessage.connect(lambda message: self.update(self.accountChanged, accountMessage=message))
        self._notes_bridge.busyChanged.connect(lambda busy: self.update(self.accountChanged, accountBusy=busy))
        self._notes_bridge.loginCompleted.connect(self.accountLoginFinished.emit)
        self._account_revision = None
        (paths.config / "notes-web-profile").mkdir(parents=True, exist_ok=True, mode=0o700)
        self.interfaces = detect_interfaces()
        interface = self.interfaces[0] if self.interfaces else None
        account_session = self.account_store.load_session()
        account = self.account_store.public_state(account_session)
        self.data = dict(devices=[], connected=False, hasPaired=False, running=False, fileReady=False, deviceName="手机",
                         peer="", computerName=socket.gethostname(), networkName=(interface.ssid or interface.name) if interface else "未连接网络",
                         qrUrl="", status="正在启动连接服务", files=[], recentFiles=[], recentHint="暂无文件",
                         transfers=[], remotePath=PHONE_ROOT, loading=False,
                         fileCategory=0, fileSort=0, albumName="", pageNumber=1, hasNextPage=False, fileHint="连接手机后，查看和管理手机文件",
                         watchedEditCount=0, watchedEditLabel="",
                         accountLoggedIn=account["logged_in"], accountName=account["name"],
                         accountAvatar=account["avatar"], accountCountry=account["country"], accountBrand=account["brand"],
                         accountBusy=False, accountMessage="",
                         castActive=False, expandActive=False, expandMode=0, audioMode="pc", qualityMode="standard", frameRate=60,
                         krdpActive=False, rdpAddress=f"{interface.address}:3389" if interface else "本机局域网IP:3389",
                         remoteEnabled=False, remoteBusy=False, remoteReady=False, remoteActive=False,
                         remoteStatus="disabled", remoteMessage="", remoteDeviceCode="", remotePassword="",
                         remoteAllowPassword=True, remoteLockAfterEnd=True, remotePeer="", remoteHistory=[],
                         notifications=[], clipboardOn=True, notificationsOn=True, hideDetails=False, autoConnect=True,
                         autoConnectHint="自动发现并连接同账号设备", logs="")
        self._remote_bridge = RemoteBridge(paths, attach=attach, parent=self)
        self._remote_bridge.changed.connect(self._sync_remote_state)
        self._remote_bridge.message.connect(self.toast.emit)
        self._sync_remote_state()
        try:
            config = json.loads((paths.config / "config.json").read_text())
            preferences = config.get("castScreenSettingMap", {}).get("linux", {})
            self.data.update(clipboardOn=preferences.get("peerClipboardOn", True), notificationsOn=preferences.get("peerNoticeOn", True),
                             hideDetails=preferences.get("isHideNotifications", False), autoConnect=config.get("Automaticdeviceconnection", True))
        except (OSError, ValueError):
            pass
        self._targets = []
        self._album_key = ""
        self._active_device = ""
        self.data.update(self._device_list(False, ""))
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
        self._recent_session = None
        self._recent_timeout = QTimer(self)
        self._recent_timeout.setSingleShot(True)
        self._recent_timeout.timeout.connect(self._recent_failed)
        self.request_deadline = 0
        self.initial_listing_requested = False
        self.log_handle = None
        self.restart_pending = False
        self.startup_reconnect_attempted = False
        self.pending_edits = {}
        self.watched_edits = {}
        self.last_remote_check = 0.0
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
        self._remote_bridge.start_if_enabled()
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
        for name in ["state", "files", "capabilities", "notifs", "screen"]:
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
        self._clear_files()
        self.update(self.connectionChanged, **self._device_list(False, ""), running=False,
                    connected=False, fileReady=False, qrUrl="", status=f"连接服务已停止（{code}）")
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

    def _device_list(self, connected, current_id):
        # Only display names and status belong in the QML model.
        try:
            store = json.loads((self.paths.config / "paired_devices.json").read_text())
        except (OSError, ValueError):
            store = {}
        entries = store.get("devices") if isinstance(store, dict) else None
        paired = {key: str(value.get("device_name") or "手机")
                  for key, value in (entries.items() if isinstance(entries, dict) else ())
                  if key and isinstance(value, dict)}
        if connected:
            if not current_id and len(paired) == 1:
                current_id = next(iter(paired))
            current_id = next((key for key in paired if key.casefold() == current_id.casefold()), current_id)
            paired.setdefault(current_id, "手机")
        self._targets = sorted(paired, key=lambda key: key != current_id)
        devices = [{"name": paired[key], "connected": connected and key == current_id} for key in self._targets]
        return dict(devices=devices, hasPaired=bool(devices),
                    deviceName=devices[0]["name"] if devices else "手机")

    def _clear_files(self):
        self.requests.clear()
        self._recent_timeout.stop()
        self._recent_session = None
        self.update(self.recentChanged, recentFiles=[], recentHint="暂无文件")
        self.pending_edits.clear()
        self.watched_edits.clear()
        self._refresh_edit_summary()
        self.initial_listing_requested = False
        self._album_key = ""
        self.update(self.filesChanged, files=[], loading=False, pageNumber=1, hasNextPage=False,
                    remotePath=PHONE_ROOT, fileCategory=0, fileSort=0, albumName="",
                    fileHint="连接手机后，查看和管理手机文件")

    @Slot()
    def poll(self):
        running = self.paths.backend_available() if self.attach else self.process.state() == QProcess.ProcessState.Running
        state = self.paths.read_json("oplus-connectd-state.json", {}) if running else {}
        capability = self.paths.read_json("oplus-connectd-capabilities.json", {}) if running else {}
        connected = bool(state.get("connected"))
        device_id = str(state.get("device_id") or "").casefold() if connected else ""
        file_ready = connected and bool(capability.get("file_ready"))
        if self.connected and (not connected or self._active_device != device_id
                               or (self.fileReady and not file_ready)):
            self._clear_files()
        self._active_device = device_id
        qr = ""
        qr_file = self.paths.runtime / "oplus-connectd-qr.svg"
        try:
            if running:
                qr = QUrl.fromLocalFile(str(qr_file)).toString() + f"?v={qr_file.stat().st_mtime_ns}"
        except OSError:
            pass
        self.update(self.connectionChanged, running=running, connected=connected, fileReady=file_ready,
                    **self._device_list(connected, device_id), peer=state.get("peer", ""), qrUrl=qr,
                    status="已连接" if connected else "等待手机连接" if running else "连接服务未运行")
        self.maybe_reconnect()
        if running and self.oshare.state() == QLocalSocket.LocalSocketState.UnconnectedState:
            socket_path = self.paths.runtime / "oplus-connectd-oshare.sock"
            if socket_path.exists():
                self.oshare.connectToServer(str(socket_path))
        self.maybe_list_files()
        self.check_edit_watches()
        screen_state = self.paths.read_json("oplus-connectd-screen.json", {}) if connected else {}
        self.update(self.screenChanged, castActive=bool(screen_state.get("cast_active")),
                    expandActive=bool(screen_state.get("expand_active")),
                    expandMode=int(screen_state.get("expand_mode", 0) or 0))
        self._sync_account_state()
        seamless = self.paths.read_json("oplus-connectd-seamless.json", {}) if running else {}
        if not self.data["autoConnect"]:
            automatic_hint = "已关闭自动连接"
        elif connected:
            automatic_hint = "已连接；手动断开后当天暂停自动连接"
        elif not self.data["accountLoggedIn"]:
            automatic_hint = "登录手机使用的同一账号后自动发现设备"
        elif not seamless.get("account_ready"):
            automatic_hint = "正在准备同账号设备的连接认证"
        elif not seamless.get("transport_ready"):
            automatic_hint = "正在启动自动连接服务"
        elif seamless.get("blocked", {}).get("ManuallyDisconnected"):
            automatic_hint = "已手动断开，今天暂停自动连接；点击连接可恢复"
        elif seamless.get("blocked", {}).get("RetryBackoff"):
            automatic_hint = "正在等待重试，将自动连接同账号设备"
        else:
            automatic_hint = "自动连接同账号设备，手动断开后当天暂停"
        self.update(self.preferencesChanged, autoConnectHint=automatic_hint)
        self._notes_bridge.renew_if_needed()
        if time.monotonic() - self.last_remote_check >= 5.0:
            self.refreshRemoteStatus()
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
            # Automatic startup must use the authenticated senseless path. An
            # ordinary outbound UKEY2 connect asks the phone for confirmation.
            self.command("senseless")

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
            request = file_list_request(state.get("device_id", ""), self.data["remotePath"], page,
                                        category=self.fileCategory, bucket=self._album_key, sort_order=self.fileSort)
        except ValueError as error:
            self.toast.emit(str(error))
            return False
        self.requests.clear()
        self.requests[request["sessionId"]] = (self.data["remotePath"], page)
        if self.oshare.write((json.dumps(request, ensure_ascii=False) + "\n").encode()) < 0:
            self.requests.clear()
            self.update(self.filesChanged, loading=False, fileHint="无法读取手机文件，请刷新重试")
            return False
        self.initial_listing_requested = True
        self.request_deadline = time.monotonic() + 15
        self.update(self.filesChanged, loading=True, fileHint="正在读取手机文件")
        return True

    @Slot()
    def refreshRecent(self):
        # A tray refresh must never change the main window's path or cancel its pending request.
        if not self.fileReady or self.oshare.state() != QLocalSocket.LocalSocketState.ConnectedState:
            self.update(self.recentChanged, recentHint="等待手机文件服务就绪")
            return
        state = self.paths.read_json("oplus-connectd-state.json", {})
        request = file_list_request(state.get("device_id", ""), PHONE_ROOT, page_size=3, category=2048, sort_order=9)
        self._recent_session = request["sessionId"]
        if self.oshare.write((json.dumps(request) + "\n").encode()) < 0:
            self._recent_failed()
            return
        self.update(self.recentChanged, recentHint="正在读取最近文件…")
        self._recent_timeout.start(15000)

    def _recent_failed(self):
        self._recent_session = None
        self._recent_timeout.stop()
        self.update(self.recentChanged, recentFiles=[], recentHint="无法读取最近文件，请在文件管理中重试")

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
            session = message.get("sessionId")
            if not isinstance(session, str):
                continue
            if session == self._recent_session:
                self._recent_timeout.stop()
                self._recent_session = None
                try:
                    recent = normalize_file_response(message, PHONE_ROOT)
                    items = [item for item in recent if not item["is_dir"]][:3]
                    self.update(self.recentChanged, recentFiles=items, recentHint="暂无文件")
                except ValueError:
                    self._recent_failed()
                continue
            request = self.requests.pop(session, None)
            if not request:
                continue
            path, page = request
            try:
                items = normalize_file_response(message, path)
                if self.fileSort == 0:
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
        self.selectCategory(2048)

    @Slot()
    def refreshFiles(self):
        self.request_files(1)

    def _browse(self, category, *, path=PHONE_ROOT, album="", key=""):
        self._album_key = key
        self.requests.clear()
        self.update(self.filesChanged, fileCategory=category, albumName=album,
                    remotePath=path, files=[], pageNumber=1, hasNextPage=False,
                    loading=False, fileSort=9 if category else 0, fileHint="等待手机文件服务就绪")
        if self.fileReady and not self.request_files(1):
            self.initial_listing_requested = False

    @Slot(int)
    def selectCategory(self, category):
        if category == 0 or category in FILE_CATEGORIES:
            self._browse(category)

    @Slot(int)
    def sortFiles(self, order):
        if order in (0, 2, 7, 9):
            self.update(self.filesChanged, fileSort=order)
            self.refreshFiles()

    @Slot(str)
    def goPath(self, path):
        if not path.startswith("/") or ".." in PurePosixPath(path).parts or any(c in path for c in "\r\n\0"):
            self.toast.emit("请输入有效的手机目录")
            return
        self._browse(0, path=str(PurePosixPath(path)))

    @Slot()
    def parentDirectory(self):
        if self.albumName:
            self.selectCategory(1)
        elif self.remotePath != PHONE_ROOT:
            self.goPath(str(PurePosixPath(self.remotePath).parent))

    @Slot(int)
    def nextPage(self, delta):
        self.request_files(max(1, self.data["pageNumber"] + delta))

    @Slot(int)
    def openEntry(self, index):
        if not 0 <= index < len(self.data["files"]):
            return
        item = self.data["files"][index]
        if item.get("bucket"):
            self._browse(1, album=item["name"], key=item["bucket"])
        elif item["is_dir"]:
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

    @Slot(int)
    def connectDevice(self, index):
        if self.connected or not 0 <= index < len(self._targets):
            return
        command = "connect" if len(self._targets) == 1 else "connect " + self._targets[index]
        if self.command(command):
            self.toast.emit("已发起连接，请在设备上确认")

    @Slot()
    def connectUsb(self):
        if not self.connected and self.hasPaired and self.command("connect usb"):
            self.toast.emit("已发起 USB 连接，请在手机上确认")

    @Slot()
    def refreshDevices(self):
        if not self.running:
            self.restart()
        else:
            self.poll()
            if self.autoConnect and not self.connected and self.accountLoggedIn:
                self.command("senseless")
            self.toast.emit("已刷新设备列表")

    @Slot()
    def disconnect(self):
        self.command("disconnect")

    def _record_transfer(self, action, paths):
        records = [{"name": PurePosixPath(path).name, "action": action, "time": time.strftime("%H:%M")}
                   for path in paths]
        self.update(self.transfersChanged, transfers=(records + self.transfers)[:100])

    @Slot(int)
    def download(self, index):
        self.downloadFiles([index])

    @Slot(int)
    def downloadRecent(self, index):
        if self.fileReady and 0 <= index < len(self.recentFiles):
            self._download_paths([self.recentFiles[index]["path"]])

    @Slot("QVariantList")
    def downloadFiles(self, indices):
        if not self.fileReady:
            return
        paths = [self.files[i]["path"] for i in indices if isinstance(i, int) and 0 <= i < len(self.files)
                 and not self.files[i].get("bucket")]
        self._download_paths(paths)

    def _download_paths(self, paths):
        try:
            if paths and self.command(file_command("get", paths)):
                self._record_transfer("下载", paths)
                self.toast.emit("下载请求已提交，完成后可在接收目录打开")
        except ValueError as error:
            self.toast.emit(str(error))

    @Slot("QVariantList")
    def upload(self, urls):
        if not self.fileReady:
            self.toast.emit("请先连接手机并授予文件访问权限")
            return
        try:
            filenames = []
            for url in urls:
                parsed = QUrl(url) if not isinstance(url, QUrl) else url
                if not parsed.isLocalFile() or not parsed.toLocalFile():
                    raise ValueError("请选择电脑上的本地文件")
                filename = Path(parsed.toLocalFile()).resolve(strict=True)
                filenames.append(str(filename))
            if filenames and self.command(file_command("put", filenames)):
                self._record_transfer("导入", filenames)
                self.toast.emit("发送请求已提交，请等待手机完成接收")
        except (OSError, ValueError) as error:
            self.toast.emit(str(error))

    @Slot()
    def openDownloads(self):
        self.paths.downloads.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.paths.downloads)))

    @staticmethod
    def file_digest(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _refresh_edit_summary(self):
        count = len(self.watched_edits)
        names = [entry["name"] for entry in self.watched_edits.values()]
        label = ""
        if count == 1:
            label = f"正在监听编辑回写：{names[0]}（保存后自动同步回手机）"
        elif count > 1:
            label = f"正在监听 {count} 个文件的编辑回写：{names[0]} 等"
        elif self.pending_edits:
            first = next(iter(self.pending_edits.values()))["name"]
            label = f"正在下载待编辑文件：{first}"
        self.update(self.editsChanged, watchedEditCount=count, watchedEditLabel=label)

    def watch_local_edit(self, local_path: Path, remote_path: str, name: str | None = None) -> bool:
        if not local_path.is_file():
            return False
        stat = local_path.stat()
        self.watched_edits[str(local_path)] = {
            "remote_path": remote_path,
            "name": name or PurePosixPath(remote_path).name or local_path.name,
            "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size,
            "sha256": self.file_digest(local_path),
        }
        self._refresh_edit_summary()
        return True

    def check_edit_watches(self):
        now = time.monotonic()
        for remote_path, pending in list(self.pending_edits.items()):
            local_path = pending["local_path"]
            if local_path.is_file():
                try:
                    stat = local_path.stat()
                except OSError:
                    continue
                is_fresh = pending["prev_mtime_ns"] is None or stat.st_mtime_ns != pending["prev_mtime_ns"]
                if is_fresh and stat.st_size > 0:
                    del self.pending_edits[remote_path]
                    self.watch_local_edit(local_path, remote_path, pending["name"])
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(local_path)))
                    self.toast.emit(f"已打开 {pending['name']}，保存修改后将自动回写到手机")
            elif now - pending["requested_at"] > 45:
                del self.pending_edits[remote_path]
                self._refresh_edit_summary()
                self.toast.emit(f"等待下载 {pending['name']} 超时，请重试")

        if not self.data["fileReady"]:
            return
        for key, entry in list(self.watched_edits.items()):
            local_path = Path(key)
            if not local_path.is_file():
                continue
            try:
                stat = local_path.stat()
            except OSError:
                continue
            if stat.st_size == 0:
                continue
            if stat.st_mtime_ns == entry["mtime_ns"] and stat.st_size == entry["size"]:
                continue
            try:
                new_hash = self.file_digest(local_path)
            except OSError:
                continue
            entry["mtime_ns"] = stat.st_mtime_ns
            entry["size"] = stat.st_size
            if new_hash == entry["sha256"]:
                continue
            entry["sha256"] = new_hash
            if self.command(edit_upload_command(str(local_path), entry["remote_path"])):
                self.toast.emit(f"检测到保存，已将修改回写到手机：{entry['name']}")

    @Slot(int)
    def editFile(self, index):
        if not 0 <= index < len(self.data["files"]):
            return
        item = self.data["files"][index]
        if item["is_dir"]:
            self.toast.emit("请选择单个文件进行编辑回写")
            return
        remote_path = item["path"]
        name = PurePosixPath(remote_path).name or item["name"]
        local_path = self.paths.downloads / name
        if local_path.is_file():
            self.watch_local_edit(local_path, remote_path, name)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(local_path)))
            self.toast.emit(f"已打开 {name}，保存修改后将自动回写到手机")
            return
        if not self.data["fileReady"]:
            self.toast.emit("请先连接手机并授予文件访问权限")
            return
        prev_mtime = local_path.stat().st_mtime_ns if local_path.is_file() else None
        if self.command(file_command("get", [remote_path])):
            self._record_transfer("编辑", [remote_path])
            self.pending_edits[remote_path] = {
                "local_path": local_path,
                "name": name,
                "requested_at": time.monotonic(),
                "prev_mtime_ns": prev_mtime,
            }
            self._refresh_edit_summary()
            self.toast.emit(f"正在下载 {name}，下载完成后将自动打开并监听保存回写")

    @Slot()
    def stopEditWatches(self):
        self.pending_edits.clear()
        self.watched_edits.clear()
        self._refresh_edit_summary()
        self.toast.emit("已停止文件编辑回写监听")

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
        if self.data["connected"]:
            self.command("push_ability")

    def save_preferences(self):
        self.paths.save_preferences(clipboard=self.data["clipboardOn"], notifications=self.data["notificationsOn"],
                                    hide_details=self.data["hideDetails"], auto_connect=self.data["autoConnect"])

    @Slot(bool)
    def setAutoConnect(self, enabled):
        self.update(self.preferencesChanged, autoConnect=enabled)
        self.save_preferences()

    def _sync_account_state(self):
        account_session = self.account_store.load_session()
        account = self.account_store.public_state(account_session)
        self.update(self.accountChanged, accountLoggedIn=account["logged_in"], accountName=account["name"],
                    accountAvatar=account["avatar"], accountCountry=account["country"], accountBrand=account["brand"])
        revision = (account["logged_in"], (account_session or {}).get("token"), (account_session or {}).get("updatedAt"))
        if self.data["running"] and revision != self._account_revision:
            if self.command("account sync"):
                self._account_revision = revision
                self._remote_bridge.account_changed()

    @Slot()
    def openAccount(self):
        self.navigate.emit("account")

    @Slot()
    def openAccountLogin(self):
        self.update(self.accountChanged, accountMessage="")
        self.accountLoginRequested.emit()

    @Slot(result=str)
    def prepareAccountBridgeScript(self):
        script_path = self.paths.runtime / "account-login-bridge.js"
        script_path.write_text(build_bridge_script("", {}), encoding="utf-8")
        script_path.chmod(0o600)
        return QUrl.fromLocalFile(str(script_path)).toString()

    @Slot(result=str)
    def prepareNotesBridgeScript(self):
        script_path = self.paths.runtime / "notes-inline-bridge.js"
        code = build_bridge_script(self._notes_bridge.current_token(), self._notes_bridge.kv)
        script_path.write_text(code, encoding="utf-8")
        script_path.chmod(0o600)
        return QUrl.fromLocalFile(str(script_path)).toString()

    @Slot(result=str)
    def notesLoginHtml(self):
        return build_login_host_html()

    @Slot(str, result=bool)
    def handleNotesNavigation(self, url):
        parsed = parse_logon_callback(url)
        if not parsed:
            return False
        code, country = parsed
        self._notes_bridge.complete_code(code, country)
        return True

    @Slot()
    def logoutAccount(self):
        self._notes_bridge.logout()
        self.toast.emit("已退出 OPPO 账号")

    @Slot()
    def openNotes(self):
        self.navigate.emit("notes")

    @Slot()
    def openNotesLogin(self):
        self.openAccountLogin()

    @Slot()
    def openNotesBrowser(self):
        QDesktopServices.openUrl(QUrl(DOMESTIC_NOTES_URL))

    @Slot()
    def startMirror(self):
        if not self.data["connected"]:
            self.toast.emit("请先连接手机后再启动投屏")
            return
        if self.command("cast"):
            viewer = PROJECT_ROOT / "src/mirror_viewer.py"
            try:
                subprocess.Popen([sys.executable, str(viewer)], start_new_session=True)
            except OSError as error:
                self.toast.emit(f"投屏查看窗口启动失败：{error}")
                return
            self.toast.emit("已发起手机投屏，请在手机端确认")

    @Slot()
    def stopMirror(self):
        if self.command("cast stop"):
            self.toast.emit("已停止手机投屏")

    @Slot(str)
    def setAudioMode(self, mode):
        if mode not in ("pc", "phone", "both"):
            return
        self.update(self.screenChanged, audioMode=mode)
        if self.data["connected"]:
            self.command(f"audio {mode}")

    @Slot(str)
    def setQualityMode(self, mode):
        if mode not in ("smooth", "standard", "hd", "uhd"):
            return
        self.update(self.screenChanged, qualityMode=mode)
        if self.data["connected"]:
            self.command(f"quality {mode}")

    @Slot(int)
    def setFrameRate(self, fps):
        if not 15 <= fps <= 240:
            return
        self.update(self.screenChanged, frameRate=fps)
        if self.data["connected"]:
            self.command(f"fps {fps}")

    @Slot(int)
    def startExpand(self, mode):
        if not self.data["connected"]:
            self.toast.emit("请先连接手机后再启动屏幕镜像或扩展")
            return
        target = 1 if int(mode) == 1 else 2
        if self.command(f"expand start {target}"):
            label = "屏幕扩展（虚拟副屏）" if target == 1 else "屏幕镜像（共享桌面）"
            self.toast.emit(f"已启动{label}，请在 KDE 屏幕共享弹窗中确认")

    @Slot()
    def stopExpand(self):
        if self.command("expand stop"):
            self.toast.emit("已停止屏幕镜像 / 扩展")

    @Slot()
    def refreshRemoteStatus(self):
        self.last_remote_check = time.monotonic()
        self._remote_bridge.refresh()
        self._sync_remote_state()

    def _sync_remote_state(self):
        state, settings = self._remote_bridge.state, self._remote_bridge.values
        self.update(self.remoteChanged, remoteEnabled=settings["enabled"], remoteBusy=bool(state["busy"]),
                    remoteReady=bool(state["ready"]), remoteActive=bool(state["active"]),
                    remoteStatus=state["status"], remoteMessage=state["message"],
                    remoteDeviceCode=state["device_code"], remotePassword=settings["password"],
                    remoteAllowPassword=settings["allow_password"], remoteLockAfterEnd=settings["lock_after_end"],
                    remotePeer=state["peer_name"], remoteHistory=state["history"])

    @Slot(bool)
    def setRemoteEnabled(self, enabled):
        self._remote_bridge.configure(enabled=enabled)

    @Slot(bool)
    def setRemoteAllowPassword(self, enabled):
        self._remote_bridge.configure(allow_password=enabled)

    @Slot(bool)
    def setRemoteLockAfterEnd(self, enabled):
        self._remote_bridge.configure(lock_after_end=enabled)

    @Slot(str)
    def setRemotePassword(self, password):
        self._remote_bridge.configure(password=password)

    @Slot()
    def retryRemote(self):
        self._remote_bridge.retry()

    @Slot()
    def stopRemote(self):
        self._remote_bridge.send("disconnect")

    @Slot()
    def clearRemoteHistory(self):
        self._remote_bridge.send("clear_history")

    @Slot(bool)
    def toggleKrdp(self, enable):
        ok, message = set_krdp_running(bool(enable))
        self.refreshRemoteStatus()
        self.toast.emit(message if ok else message)

    @Slot()
    def openKrdpSettings(self):
        _ok, message = open_krdp_settings()
        self.toast.emit(message)

    @Slot()
    def showLogs(self):
        self.logsChanged.emit()
        self.navigate.emit("logs")

    def shutdown(self):
        self.timer.stop()
        self._recent_timeout.stop()
        self._notes_bridge.close()
        self._remote_bridge.close()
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

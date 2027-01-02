"""Qt Quick controller for the original-style Linux desktop interface."""
from pathlib import Path, PurePosixPath
import hashlib
import json
import os
import socket
import time

from PySide6.QtCore import QObject, Property, QProcess, QProcessEnvironment, QRect, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtNetwork import QLocalSocket

from native_backend import (
    ALBUM_DOWNLOAD, album_download_ready,
    NativePaths,
    independent_upload,
    verified_version,
    LanInterface,
    PHONE_ROOT,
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
from assistant_web import AssistantWeb
from assistant_controller import Assistant
from assistant_gateway import Gateway
from assistant_pair import AssistantPair
from remote_control import detect_remote_control_status, open_krdp_settings, set_krdp_running
from remote_bridge import RemoteBridge
from remote_paste import RemotePaste
from phone_files import FileWorkspace
from phone_thumbnails import PhoneThumbnails
from phone_video import PhoneVideo
from incoming_files import IncomingFiles
from transfer_queue import TransferQueue
from device_search import SearchController
from search_history import SearchHistory
from notes_search import NotesSearch
from client_support import ClientSupport
from cast_controller import CastController
from key_mouse import KeyMouse
from desktop_share import DesktopShare
import desktop_integration
import phone_notifications
from phone_handoff import PhoneHandoff
from phone_metadata import FileMetadata
from phone_folders import PhoneFolders
from album_folders import AlbumFolders
from screen_request import CAPABILITY, ScreenRequest, restriction
from cast_export import CastExport
from nearby_devices import NearbyDevices
from phone_sync import PhoneSync
from phone_watch import FileWatch
from edit_checks import EditChecks, source_time
from file_views import FileViews, Listing, ORDERS
from notice_privacy import NoticePrivacy
from phone_paste import PhonePaste
from desktop_files import DesktopFiles


def value_property(name, kind, signal):
    return Property(kind, lambda self: self.data[name], notify=signal)


class NativeController(QObject):
    connectionChanged = Signal()
    connectionAdded = Signal()
    autostartChanged = Signal()
    downloadsChanged = Signal()
    deviceSwitched = Signal()
    filesChanged = Signal()
    fileActionsChanged = Signal()
    recentChanged = Signal()
    transfersChanged = Signal()
    previewReady = Signal(str, str, str, str)
    thumbnailReady = Signal(int, int, str)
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

    @Property("QVariantMap", notify=connectionChanged)
    def screenRestrictions(self):
        switches = self.devices[0].get("switches") if self.connected and self.devices else None
        forwarded = self.transport == "usb" and self.peer == "127.0.0.1"
        return {mode: restriction(mode, switches, forwarded) for mode in CAPABILITY}

    autostart = Property(bool, lambda self: self._autostart[0], notify=autostartChanged)
    autostartConflict = Property(bool, lambda self: self._autostart[1], notify=autostartChanged)
    search = Property(QObject, lambda self: self._search, constant=True)
    searchHistory = Property(QObject, lambda self: self._search_history, constant=True)
    noteSearch = Property(QObject, lambda self: self._note_search, constant=True)
    support = Property(QObject, lambda self: self._support, constant=True)
    cast = Property(QObject, lambda self: self._cast, constant=True)
    keyMouse = Property(QObject, lambda self: self._key_mouse, constant=True)
    share = Property(QObject, lambda self: self._share, constant=True)
    screenRequest = Property(QObject, lambda self: self._screen_request, constant=True)
    castExport = Property(QObject, lambda self: self._cast_export, constant=True)
    nearby = Property(QObject, lambda self: self._nearby, constant=True)
    phoneSync = Property(QObject, lambda self: self._phone_sync, constant=True)
    editChecks = Property(QObject, lambda self: self._edit_checks, constant=True)
    fileWatch = Property(QObject, lambda self: self._file_watch, constant=True)
    fileMetadata = Property(QObject, lambda self: self._file_metadata, constant=True)
    phoneFolders = Property(QObject, lambda self: self._phone_folders, constant=True)
    albumFolders = Property(QObject, lambda self: self._album_folders, constant=True)
    remotePaste = Property(QObject, lambda self: self._remote_paste, constant=True)
    phoneVideo = Property(QObject, lambda self: self._phone_video, constant=True)
    multiDevice = value_property("multiDevice", bool, connectionChanged)
    connectionHint = value_property("connectionHint", str, connectionChanged)
    usbChoices = value_property("usbChoices", "QVariantList", connectionChanged)
    connecting = value_property("connecting", bool, connectionChanged)
    onlineCount = value_property("onlineCount", int, connectionChanged)
    transport = value_property("transport", str, connectionChanged)
    hasPaired = value_property("hasPaired", bool, connectionChanged)
    running = value_property("running", bool, connectionChanged)
    fileReady = value_property("fileReady", bool, connectionChanged)
    albumDownloadReady = value_property("albumDownloadReady", bool, connectionChanged)
    uploadReady = Property(bool, lambda self: self.fileReady or self.data["independentUpload"],
                           notify=connectionChanged)
    verifiedDownloadReady = value_property("verifiedDownloadReady", bool, connectionChanged)
    verifiedFolderReady = value_property("verifiedFolderReady", bool, connectionChanged)
    managementReady = Property(bool, lambda self: self.fileReady or self.data["managementReady"],
                               notify=connectionChanged)
    deviceName = value_property("deviceName", str, connectionChanged)
    devices = value_property("devices", "QVariantList", connectionChanged)
    downloadsPath = Property(str, lambda self: str(self.paths.downloads), notify=downloadsChanged)
    downloadsUrl = Property(QUrl, lambda self: QUrl.fromLocalFile(str(self.paths.downloads)), notify=downloadsChanged)
    downloadsFixed = Property(bool, lambda self: self.paths.download_override, constant=True)
    uiSettingsUrl = Property(QUrl, lambda self: QUrl.fromLocalFile(str(self.paths.config / "ui.ini")), constant=True)
    peer = value_property("peer", str, connectionChanged)
    computerName = value_property("computerName", str, connectionChanged)
    networkName = value_property("networkName", str, connectionChanged)
    qrUrl = value_property("qrUrl", str, connectionChanged)
    status = value_property("status", str, connectionChanged)
    transfers = value_property("transfers", "QVariantList", transfersChanged)
    activeTransfers = value_property("activeTransfers", int, transfersChanged)
    files = value_property("files", "QVariantList", filesChanged)
    recentFiles = value_property("recentFiles", "QVariantList", recentChanged)
    recentRevision = value_property("recentRevision", int, recentChanged)
    desktopFiles = Property(QObject, lambda self: self._desktop_files, constant=True)
    phonePaste = Property(QObject, lambda self: self._phone_paste, constant=True)
    handoff = Property(QObject, lambda self: self._handoff, constant=True)
    appRelay = value_property("appRelay", bool, preferencesChanged)
    incomingFiles = Property(QObject, lambda self: self._incoming_files, constant=True)
    recentHint = value_property("recentHint", str, recentChanged)
    remotePath = value_property("remotePath", str, filesChanged)
    loading = value_property("loading", bool, filesChanged)
    fileCategory = value_property("fileCategory", int, filesChanged)
    albumName = value_property("albumName", str, filesChanged)
    fileSort = value_property("fileSort", int, filesChanged)
    fileReverse = value_property("fileReverse", bool, filesChanged)
    fileGrid = value_property("fileGrid", bool, filesChanged)
    filePages = value_property("filePages", int, filesChanged)
    pageNumber = value_property("pageNumber", int, filesChanged)
    hasNextPage = value_property("hasNextPage", bool, filesChanged)
    fileHint = value_property("fileHint", str, filesChanged)
    fileRevision = value_property("fileRevision", int, filesChanged)
    fileBusy = value_property("fileBusy", bool, fileActionsChanged)
    clipboardLabel = value_property("clipboardLabel", str, fileActionsChanged)
    searchWord = value_property("searchWord", str, fileActionsChanged)
    watchedEditCount = value_property("watchedEditCount", int, editsChanged)
    watchedEditLabel = value_property("watchedEditLabel", str, editsChanged)
    notifications = value_property("notifications", "QVariantList", notificationsChanged)
    clipboardOn = value_property("clipboardOn", bool, preferencesChanged)
    richClipboard = value_property("richClipboard", bool, preferencesChanged)
    imageClipboard = value_property("imageClipboard", bool, preferencesChanged)
    notificationsOn = value_property("notificationsOn", bool, preferencesChanged)
    fileReminders = value_property("fileReminders", bool, preferencesChanged)
    hideDetails = value_property("hideDetails", bool, preferencesChanged)
    hideWhileSharing = value_property("hideWhileSharing", bool, preferencesChanged)
    noticesPaused = value_property("noticesPaused", bool, notificationsChanged)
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
    assistantWeb = Property(QObject, lambda self: self._assistant_web, constant=True)
    assistant = Property(QObject, lambda self: self._assistant, constant=True)
    assistantGateway = Property(QObject, lambda self: self._gateway, constant=True)
    assistantPair = Property(QObject, lambda self: self._assistant_pair, constant=True)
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
    remoteShare = value_property("remoteShare", str, remoteChanged)
    remoteClipboard = value_property("remoteClipboard", bool, remoteChanged)
    remoteUnlockPrompt = value_property("remoteUnlockPrompt", bool, remoteChanged)
    remotePrivacyScreen = value_property("remotePrivacyScreen", bool, remoteChanged)
    remoteFilesReady = value_property("remoteFilesReady", bool, remoteChanged)
    remoteFileOnly = value_property("remoteFileOnly", bool, remoteChanged)
    remoteSending = value_property("remoteSending", bool, remoteChanged)
    remoteTransfer = value_property("remoteTransfer", str, remoteChanged)
    remoteReceiving = value_property("remoteReceiving", bool, remoteChanged)
    remoteIncoming = value_property("remoteIncoming", str, remoteChanged)
    remotePeer = value_property("remotePeer", str, remoteChanged)
    remoteHistory = value_property("remoteHistory", "QVariantList", remoteChanged)
    logs = value_property("logs", str, logsChanged)

    def __init__(self, paths: NativePaths, *, attach=False, parent=None):
        super().__init__(parent)
        self.paths = paths
        self.attach = attach
        self._autostart = desktop_integration.autostart_state()
        self._online_ids = None
        self._drag_target = None
        self.account_store = AccountSessionStore(paths.config)
        self._notes_bridge = AccountBridge(self.account_store, self._sync_account_state, self)
        self._assistant_web = AssistantWeb(self)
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
        self.data = dict(multiDevice=False, connecting=False, usbChoices=[], connectionHint="", onlineCount=0,
                         transport="", devices=[], connected=False, hasPaired=False, running=False, fileReady=False, albumDownloadReady=False,
                         managementReady=False, independentUpload=False, verifiedDownloadReady=False,
                         verifiedFolderReady=False, deviceName="手机",
                         peer="", computerName=socket.gethostname(), networkName=(interface.ssid or interface.name) if interface else "未连接网络",
                         qrUrl="", status="正在启动连接服务", files=[], recentFiles=[], recentHint="暂无文件", recentRevision=0,
                         transfers=[], activeTransfers=0, remotePath=PHONE_ROOT, loading=False,
                         fileRevision=0, fileBusy=False, clipboardLabel="", searchWord="",
                         fileCategory=0, fileSort=0, albumName="", pageNumber=1, hasNextPage=False, fileHint="连接手机后，查看和管理手机文件",
                         fileGrid=True, fileReverse=False, filePages=0,
                         watchedEditCount=0, watchedEditLabel="",
                         accountLoggedIn=account["logged_in"], accountName=account["name"],
                         accountAvatar=account["avatar"], accountCountry=account["country"], accountBrand=account["brand"],
                         accountBusy=False, accountMessage="",
                         castActive=False, expandActive=False, expandMode=0, audioMode="pc", qualityMode="standard", frameRate=60,
                         krdpActive=False, rdpAddress=f"{interface.address}:3389" if interface else "本机局域网IP:3389",
                         remoteEnabled=False, remoteBusy=False, remoteReady=False, remoteActive=False,
                         remoteStatus="disabled", remoteMessage="", remoteDeviceCode="", remotePassword="",
                         remoteAllowPassword=True, remoteLockAfterEnd=True, remotePeer="", remoteHistory=[],
                         notifications=[], noticesPaused=False, hideWhileSharing=True, clipboardOn=True,
                         richClipboard=False, imageClipboard=False, notificationsOn=True,
                         fileReminders=True, appRelay=False, hideDetails=False, autoConnect=True,
                         autoConnectHint="自动发现并连接同账号设备", logs="")
        self._remote_bridge = RemoteBridge(paths, attach=attach, parent=self)
        self._remote_paste = RemotePaste(self, self._remote_bridge)
        self._remote_send_session = ""
        self._remote_bridge.changed.connect(self._sync_remote_state)
        self._remote_bridge.message.connect(self.toast.emit)
        self._sync_remote_state()
        try:
            config = json.loads((paths.config / "config.json").read_text())
            preferences = config.get("castScreenSettingMap", {}).get("linux", {})
            self.data.update(clipboardOn=preferences.get("peerClipboardOn", True), notificationsOn=preferences.get("peerNoticeOn", True),
                             richClipboard=preferences.get("richClipboard") is True,
                             imageClipboard=preferences.get("imageClipboard") is True,
                             appRelay=config.get("AppRelay") is True,
                             fileReminders=config.get("Newfilereminder") is not False,
                             hideWhileSharing=preferences.get("hideNotificationsWhileSharing") is not False,
                             hideDetails=preferences.get("isHideNotifications", False), autoConnect=config.get("Automaticdeviceconnection", True))
        except (OSError, ValueError):
            pass
        self._targets = []
        self._pending_device_action = None
        self._connection_sequence = None
        self._usb_serials = []
        self._album_key = ""
        self._active_device = ""
        self._handled_notices = set()
        self._notice_privacy = NoticePrivacy(self)
        self._selection = None
        self._upload_target = None
        self.workspace = FileWorkspace(self)
        self._file_metadata = FileMetadata(self)
        self.file_views = FileViews(self)
        self._file_watch = FileWatch(self)
        self._phone_folders = PhoneFolders(self)
        self._album_folders = AlbumFolders(self)
        self._incoming_files = IncomingFiles(self)
        self._handoff = PhoneHandoff(self)
        self._desktop_files = DesktopFiles(self)
        self._phone_paste = PhonePaste(self)
        self._search = SearchController(self)
        self._search_history = SearchHistory(self)
        self._search_history.accountChanged.connect(self._search.clear)
        self._note_search = NotesSearch(self)
        self._support = ClientSupport(self)
        self._cast = CastController(self)
        self._key_mouse = KeyMouse(self)
        self._share = DesktopShare(self)
        self._screen_request = ScreenRequest(self)
        self._cast_export = CastExport(self)
        self._nearby = NearbyDevices(self)
        self._phone_sync = PhoneSync(self)
        self._assistant = Assistant(self, account_session)
        self._gateway = Gateway(self)
        self._assistant_pair = AssistantPair(self)
        self.connectionAdded.connect(lambda: self._support.record("connected"))
        self.thumbnails = PhoneThumbnails(self)
        self._phone_video = PhoneVideo(self)
        self._tracked = False
        self._ready_peers = set()
        self._album_peers = set()
        self._upload_peers = set()
        self.transfer_queue = TransferQueue(self)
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
        self._edit_checks = EditChecks(self)
        self.last_remote_check = 0.0
        self.timer = QTimer(self)
        self.timer.setInterval(800)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        QTimer.singleShot(0, self.start)

    def update(self, signal, **values):
        if any(self.data.get(key) != value for key, value in values.items()):
            if "files" in values:
                self._file_metadata.closeDetails()
                self._phone_folders.reset()
                self._album_folders.reset()
                self.data["fileRevision"] += 1
            if "recentFiles" in values:
                self.data["recentRevision"] += 1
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
        if not self.paths.binary.is_file():
            self.update(self.connectionChanged, status="请检查原生连接服务是否已构建")
            return
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        self.restart_pending = False
        self.startup_reconnect_attempted = False
        self.initial_listing_requested = False
        self.oshare.abort()
        self.requests.clear()
        for name in ["state", "files", "capabilities", "notifs", "screen", "connection",
                     "new-files", "handoff", "screen-request", "cast-export"]:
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
        interface = self.interfaces[0] if self.interfaces else LanInterface("lo", "127.0.0.1", 8)
        self.process.start(str(self.paths.binary), self.paths.arguments(interface, self.data["computerName"]))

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
        self._nearby.stop()
        self._phone_sync.sync({})
        self.transfer_queue.interrupt()
        self._ready_peers.clear()
        self._album_peers.clear()
        self._upload_peers.clear()
        self._phone_video.sync({})
        self._incoming_files.reset()
        self._handled_notices.clear()
        self._handoff.sync({})
        self._screen_request.sync({})
        self.update(self.notificationsChanged, notifications=[])
        self._key_mouse.sync({})
        self._share.sync({}, {})
        self.update(self.screenChanged, expandActive=False, expandMode=0)
        self._clear_files()
        self.update(self.connectionChanged, **self._device_list(False, ""), running=False,
                    connected=False, fileReady=False, albumDownloadReady=False, managementReady=False, independentUpload=False,
                    verifiedDownloadReady=False, verifiedFolderReady=False,
                    qrUrl="", status=f"连接服务已停止（{code}）")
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

    def _device_list(self, connected, current_id, online=()):
        # Never send raw pairing records or network identifiers to QML.
        try:
            store = json.loads((self.paths.config / "paired_devices.json").read_text())
        except (OSError, ValueError):
            store = {}
        entries = store.get("devices") if isinstance(store, dict) else None
        tablets = {key.casefold() for key, value in (entries.items() if isinstance(entries, dict) else ())
                   if isinstance(value, dict) and value.get("device_type") == 10}
        paired = {key: str(value.get("device_name") or ("平板" if key.casefold() in tablets else "手机"))
                  for key, value in (entries.items() if isinstance(entries, dict) else ())
                  if key and isinstance(value, dict)}
        if connected:
            if not current_id and len(paired) == 1:
                current_id = next(iter(paired))
            current_id = next((key for key in paired if key.casefold() == current_id.casefold()), current_id)
            paired.setdefault(current_id, "手机")
        ids = {key.casefold(): key for key in paired}
        if connected:
            for key in online:
                entry = online[key]
                if entry.get("device_type") == 10:
                    tablets.add(key)
                elif entry.get("device_type") == 8:
                    tablets.discard(key)
                if not isinstance(entries, dict) or ids.get(key) not in entries:
                    name = entry.get("device_name")
                    paired[ids.get(key, key)] = (name if isinstance(name, str) and name else
                                                  "平板" if key in tablets else "手机")
        self._targets = sorted(paired, key=lambda key: (key != current_id, key.casefold() not in online))
        devices = [{"name": paired[key], "connected": connected and (key == current_id or key.casefold() in online)}
                   for key in self._targets]
        for key, item in zip(self._targets, devices):
            if key.casefold() in tablets:
                item["tablet"] = True
            if item["connected"] and key.casefold() in online:
                entry = online[key.casefold()]
                battery = entry.get("battery")
                if isinstance(battery, dict):
                    level = battery.get("level")
                    if type(level) is int and 0 <= level <= 100 and type(battery.get("charging")) is bool:
                        item.update(level=level, charging=battery["charging"])
                settings = entry.get("phone_switches")
                if isinstance(settings, dict):
                    item["switches"] = {k: settings[k] for k in (
                        "notifications", "new", "clipboard", "handoff", "html", "interactive",
                        "keyboard", "expand", "game", "cast"
                    ) if type(settings.get(k)) is bool}
        return dict(devices=devices, hasPaired=bool(devices),
                    deviceName=devices[0]["name"] if devices else "手机")

    def _clear_files(self):
        self.file_views.reset()
        self._file_watch.reset()
        self._cast_export.clear()
        self._desktop_files.release()
        self._phone_paste.clear()
        self._search.disconnect_device()
        self._drag_target = None
        self._upload_target = None
        self.requests.clear()
        self.thumbnails.clear()
        self.workspace.reset()
        self._file_metadata.reset()
        self._phone_folders.reset()
        self._album_folders.reset()
        self.data["fileRevision"] += 1
        self._recent_timeout.stop()
        self._recent_session = None
        self.update(self.recentChanged, recentFiles=[], recentHint="暂无文件")
        self._edit_checks.reset()
        self.pending_edits.clear()
        self.watched_edits.clear()
        self._refresh_edit_summary()
        self.initial_listing_requested = False
        self._album_key = ""
        self.update(self.filesChanged, files=[], loading=False, pageNumber=1, hasNextPage=False,
                    remotePath=PHONE_ROOT, fileCategory=0, fileSort=0, albumName="", fileReverse=False, fileGrid=True, filePages=0,
                    fileHint="连接手机后，查看和管理手机文件")

    @Slot()
    def poll(self):
        running = self.paths.backend_available() if self.attach else self.process.state() == QProcess.ProcessState.Running
        state = self.paths.read_json("oplus-connectd-state.json", {}) if running else {}
        capability = self.paths.read_json("oplus-connectd-capabilities.json", {}) if running else {}
        connected = bool(state.get("connected"))
        device_id = str(state.get("device_id") or "").casefold() if connected else ""
        multi = state.get("multi_device") is True
        if multi:
            capability = state  # Same atomic snapshot as the active device.
        online = {str(p["device_id"]).casefold(): p for p in (state.get("devices") or [])
                  if connected and isinstance(p, dict) and p.get("device_id")}
        file_ready = (connected and bool(capability.get("file_ready"))
                      and str(capability.get("device_id") or device_id).casefold() == device_id)
        management_ready = file_ready or bool(multi and connected and device_id and state.get("management_ready") is True)
        self._tracked = file_ready and capability.get("transfer_api") == 1
        self.thumbnails.enabled = file_ready and capability.get("thumbnail_api") == 1
        self._ready_peers = {key for key, p in online.items() if p.get("file_ready") and p.get("transfer_api") == 1}
        self._album_peers = {key for key, p in online.items() if multi and key != device_id and album_download_ready(p)}
        if self._tracked and multi and album_download_ready(state):
            self._album_peers.add(device_id)
        self._upload_peers = {key for key, p in online.items() if multi and key != device_id and independent_upload(p)}
        verified_downloads = {key for key, p in online.items() if verified_version(p)}
        version = verified_version(state) if multi and management_ready and device_id else 0
        upload = bool(version and independent_upload(state))
        if upload:
            self._upload_peers.add(device_id)
        if version:
            verified_downloads.add(device_id)
        if self._tracked:
            self._ready_peers.add(device_id)
        selection = state.get("selection") if multi else None
        entering = connected and (not self.connected or not self.managementReady and management_ready)
        switched = self.connected and (self._active_device != device_id or self._selection != selection)
        if switched or self.connected and (not connected or self.managementReady and not management_ready
                                           or self.fileReady and not file_ready or self.uploadReady and not (file_ready or upload)):
            self._clear_files()
        self._active_device = device_id
        self._selection = selection
        if entering or switched and connected:
            self.update(self.filesChanged, **self.file_views.open(self.fileCategory))
        if multi and connected:
            self._edit_checks.observe(state)
        self._phone_video.sync(state)
        qr = ""
        qr_file = self.paths.runtime / "oplus-connectd-qr.svg"
        try:
            if running and (self.interfaces or self.attach):
                qr = QUrl.fromLocalFile(str(qr_file)).toString() + f"?v={qr_file.stat().st_mtime_ns}"
        except OSError:
            pass
        self.update(self.connectionChanged, running=running, connected=connected, fileReady=file_ready,
                    albumDownloadReady=bool(device_id and device_id in self._album_peers),
                    managementReady=management_ready, independentUpload=upload,
                    verifiedDownloadReady=bool(version), verifiedFolderReady=version == 2,
                    **self._device_list(connected, device_id, online), peer=state.get("peer", ""), qrUrl=qr,
                    multiDevice=multi, onlineCount=len(online) or int(connected), transport=state.get("transport", ""),
                    status="已连接" if connected else "等待手机连接" if running else "连接服务未运行")
        if switched:
            self.deviceSwitched.emit()
        ids = set(online) or ({device_id} if connected else set())
        added = self._online_ids is not None and bool(ids - self._online_ids)
        self._online_ids = ids
        if added and not self.attach:
            self.connectionAdded.emit()
        self.transfer_queue.tick()
        self.thumbnails.tick()
        self.transfer_queue.disconnect_unavailable(self._ready_peers, self._upload_peers, verified_downloads)
        self._connection_result(running)
        self.maybe_reconnect()
        if running and self.oshare.state() == QLocalSocket.LocalSocketState.UnconnectedState:
            socket_path = self.paths.runtime / "oplus-connectd-oshare.sock"
            if socket_path.exists():
                self.oshare.connectToServer(str(socket_path))
        self.maybe_list_files()
        self.check_edit_watches()
        screen_state = self.paths.read_json("oplus-connectd-screen.json", {}) if connected else {}
        sharing, mode = self.share.sync(state if connected else {}, screen_state)
        self.update(self.screenChanged, castActive=bool(screen_state.get("cast_active")),
                    expandActive=sharing, expandMode=mode)
        self._cast.sync(state, screen_state)
        self._cast_export.sync(state, screen_state)
        self._key_mouse.sync(state)
        self._screen_request.sync(state)
        self._phone_sync.sync(state)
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
        notices = phone_notifications.rows(self.paths.read_json(phone_notifications.SNAPSHOT, []) if connected else [],
                                           state, self.notificationsOn and not self.cast.game, self.hideDetails)
        notices = self._notice_privacy.filter(notices)
        self._handled_notices.intersection_update(row["token"] for row in notices)
        self.update(self.notificationsChanged, notifications=notices)
        self._incoming_files.sync(state=state)
        self._handoff.sync(state)
        self.workspace.check_timeout(time.monotonic())
        self._file_watch.tick(state)
        self._file_metadata.tick()
        self._phone_folders.tick(time.monotonic())
        self._album_folders.tick()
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
        if self.managementReady and not self.initial_listing_requested and self.oshare.state() == QLocalSocket.LocalSocketState.ConnectedState:
            self.initial_listing_requested = self.request_files(1)

    def active_file_device(self, *, management=False, verified_download=False, verified_folder=False, upload=False, album=False):
        state = self.paths.read_json("oplus-connectd-state.json", {})
        if not isinstance(state, dict):
            raise ValueError("设备状态不可用，请重新连接")
        device = str(state.get("device_id") or "")
        available = self.managementReady if management else self.fileReady
        allowed = state.get("file_ready") or management and state.get("management_ready") is True
        if album:
            available = self.multiDevice and self.albumDownloadReady and self.peer_album_ready(self._active_device)
            allowed = (state.get("multi_device") is True and type(state.get("selection")) is int
                       and album_download_ready(state))
        if upload and not self.fileReady:
            available = self.multiDevice and self.uploadReady and self._active_device in self._upload_peers
            allowed = (state.get("multi_device") is True and independent_upload(state)
                       and state.get("transport") == self.transport)
        if verified_download or verified_folder:
            available = (self.multiDevice and self.verifiedDownloadReady and not self.fileReady
                         and (not verified_folder or self.verifiedFolderReady))
            allowed = (state.get("multi_device") is True and verified_version(state) >= (2 if verified_folder else 1)
                       and state.get("transport") == self.transport)
        if (not available or not state.get("connected") or device.casefold() != self._active_device
                or self.multiDevice and (not device or not allowed
                                         or state.get("selection") != self._selection)):
            raise ValueError("设备已切换，请重新选择文件")
        return device

    def _listing_device(self):
        # Old single-device backends could omit the identity entirely.
        return self.active_file_device(management=True) if self._active_device or self.multiDevice else ""

    def write_file_request(self, request):
        if self.oshare.state() != QLocalSocket.LocalSocketState.ConnectedState:
            return False
        data = (json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        return len(data) <= 60 * 1024 and self.oshare.write(data) == len(data)

    def extend_file_timeout(self, seconds):
        self.request_deadline = time.monotonic() + seconds

    @Slot(str, "QVariantList", str, int, result=bool)
    def fileAction(self, action, indices, value, revision):
        try:
            self.workspace.perform(action, indices, value, revision, time.monotonic())
            return True
        except ValueError as error:
            self.toast.emit(str(error))
            return False

    @Slot(str)
    def searchPhone(self, term):
        self.workspace.start_search(term)

    @Slot()
    def endSearch(self):
        self.workspace.leave_search()

    def request_files(self, page=1, *, redirected=False):
        if not self.managementReady:
            self.toast.emit("请先连接手机并授予文件访问权限")
            return False
        if self.oshare.state() != QLocalSocket.LocalSocketState.ConnectedState:
            return False
        try:
            physical = self.file_views.physical(page)
            request = file_list_request(self._listing_device(), self.data["remotePath"], physical,
                                        category=self.fileCategory, bucket=self._album_key, sort_order=self.fileSort,
                                        source_package=self._file_metadata.source(self.fileCategory))
        except ValueError as error:
            self.toast.emit(str(error))
            return False
        self.requests.clear()
        self.requests[request["sessionId"]] = Listing(self.remotePath, page, physical, request["api"],
                                                       self.file_views.scope(), redirected)
        if not self.write_file_request(request):
            self.requests.clear()
            self.update(self.filesChanged, loading=False, fileHint="无法读取手机文件，请刷新重试")
            return False
        self._file_watch.refreshed()
        self.initial_listing_requested = True
        self.request_deadline = time.monotonic() + 15
        self.update(self.filesChanged, loading=True, fileHint="正在读取手机文件")
        return True

    @Slot()
    def refreshRecent(self):
        # A tray refresh must never change the main window's path or cancel its pending request.
        if self._recent_session:
            return
        if not self.managementReady or self.oshare.state() != QLocalSocket.LocalSocketState.ConnectedState:
            self.update(self.recentChanged, recentFiles=[], recentHint="等待手机文件服务就绪")
            return
        try:
            request = file_list_request(self._listing_device(), PHONE_ROOT, page_size=3, category=2048, sort_order=9)
        except ValueError:
            self._recent_failed()
            return
        self._recent_session = request["sessionId"]
        if not self.write_file_request(request):
            self._recent_failed()
            return
        self.update(self.recentChanged, recentFiles=[], recentHint="正在读取最近文件…")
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
            if message.get("deviceId") and self._active_device and str(message["deviceId"]).casefold() != self._active_device:
                continue
            if self._file_watch.handle(message) or self._search.handle(message):
                continue
            session = message.get("sessionId")
            if not isinstance(session, str):
                continue
            if (self.thumbnails.handle(session, message) or self.workspace.handle(session, message)
                    or self._file_metadata.handle(session, message) or self._cast_export.handle(session, message)
                    or self._key_mouse.drop.details(session, message)
                    or self._phone_folders.handle(session, message) or self._edit_checks.handle(session, message)
                    or self._album_folders.handle(session, message)):
                continue
            if session == self._recent_session:
                if message.get("api", "file.category.query") != "file.category.query":
                    continue
                self._recent_timeout.stop()
                self._recent_session = None
                try:
                    recent = normalize_file_response(message, PHONE_ROOT)
                    items = [item for item in recent if not item["is_dir"]][:3]
                    self.update(self.recentChanged, recentFiles=items, recentHint="暂无文件")
                except ValueError:
                    self._recent_failed()
                continue
            request = self.requests.get(session)
            if not request or message.get("api", request.api) != request.api:
                continue
            del self.requests[session]
            if request.scope != self.file_views.scope():
                continue
            path = request.path
            try:
                items = normalize_file_response(message, path, recycle_bin=self.fileCategory == 1001)
                page, has_next, physical, pages = self.file_views.position(request, message, len(items))
                if has_next is None:
                    if not self.request_files(page, redirected=True):
                        self.update(self.filesChanged, loading=False, fileHint="无法读取倒序页面，请刷新后重试")
                    continue
                self.thumbnails.listed(items, path, physical)
                self.file_views.sort(items)
                self.describe_files(items)
                if not items and page > 1 and self.request_files(page - 1):
                    continue
                paged = has_next or page > 1
                hint = f"本页 {len(items)} 项" if paged else f"共 {len(items)} 项"
                if paged and self.fileReverse and not pages:
                    hint += "，仅本页倒序"
                self.update(self.filesChanged, files=items, remotePath=path, pageNumber=page, hasNextPage=has_next,
                            filePages=pages, loading=False, fileHint=hint)
            except ValueError as error:
                self.update(self.filesChanged, loading=False, fileHint=str(error))

    def describe_files(self, items):
        for item in items:
            if item.get("bucket"):
                item["typeLabel"] = "相册"
                item["sizeLabel"] = f"{item['photoCount']} 张" if item.get("photoCount", -1) >= 0 else ""
                continue
            item["sizeLabel"] = "" if item["is_dir"] else self.format_size(item["size"])
            item["typeLabel"] = "文件夹" if item["is_dir"] else (PurePosixPath(item["name"]).suffix[1:].upper() or "文件")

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
        self._file_metadata.refresh()
        if self.searchWord:
            self.searchPhone(self.searchWord)
        else:
            self.request_files(self.pageNumber)

    def _browse(self, category, *, path=PHONE_ROOT, album="", key=""):
        self.workspace.leave_search(refresh=False)
        self._album_key = key
        self.requests.clear()
        self.update(self.filesChanged, fileCategory=category, albumName=album,
                    remotePath=path, files=[], pageNumber=1, hasNextPage=False,
                    loading=False, fileHint="等待手机文件服务就绪", **self.file_views.open(category))
        if self.managementReady and not self.request_files(1):
            self.initial_listing_requested = False

    @Slot(int)
    def selectCategory(self, category):
        if category == 0 or any(row["key"] == category and category > 0 for row in self._file_metadata.menu):
            self._browse(category)

    @Slot(int)
    def sortFiles(self, order):
        if (order not in ORDERS or self.searchWord or self.fileBusy or not self.managementReady
                or self.loading):
            return
        reverse = order == self.fileSort and not self.fileReverse
        self.file_views.reset()
        self.update(self.filesChanged, fileSort=order, fileReverse=reverse,
                    filePages=0, pageNumber=1, hasNextPage=False, files=[])
        self.file_views.remember()
        if not self.request_files(1):
            self.update(self.filesChanged, fileHint="等待手机文件服务就绪")
            self.initial_listing_requested = False

    @Slot()
    def toggleFileView(self):
        if self.managementReady:
            self.update(self.filesChanged, fileGrid=not self.fileGrid)
            self.file_views.remember()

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
        if self.fileCategory == 1001 or not 0 <= index < len(self.data["files"]):
            return
        item = self.data["files"][index]
        if item.get("bucket"):
            self._browse(1, album=item["name"], key=item["bucket"])
        elif item["is_dir"]:
            self.goPath(item["path"])
        elif self._phone_video.eligible(item):
            self._phone_video.start(item)
        elif not self.fileReady:
            self.toast.emit("手机文件传输服务尚未就绪，暂时无法预览或下载")
        elif self._tracked and self.preview_kind(item["name"]):
            self.previewFile(index)
        else:
            self.download(index)

    def command(self, text):
        try:
            verb = text.partition(" ")[0]
            if self.multiDevice and verb not in {"account", "senseless", "connect", "discovery", "peer",
                                                 "transfer", "cancel_transfer", "forget", "push_ability"}:
                if not self._active_device:
                    raise ValueError("请先选择已连接的设备")
                text = f"peer {self._active_device} {text}"
            send_control(self.paths, text)
            return True
        except (OSError, ValueError) as error:
            self.toast.emit(f"操作失败：{error}")
            return False

    @Slot()
    def retryFileService(self):
        if self.managementReady and not self.fileReady and self.command("retry_files"):
            self.toast.emit("正在等待手机返回传输信息，可继续浏览文件")

    @Slot()
    def reconnect(self):
        self.command("connect")

    def _connection_result(self, running):
        event = self.paths.read_json("oplus-connectd-connection.json", {}) if running else {}
        seq = event.get("seq") if isinstance(event, dict) else None
        if seq == self._connection_sequence:
            return
        self._connection_sequence = seq
        status = event.get("status") if seq else "idle"
        messages = {
            "connecting": "正在连接设备…", "usb_confirm": "请在手机上确认连接",
            "lan_confirm": "请在所选手机或平板上确认连接",
            "nearby_lost": "附近设备已离开或地址发生变化，请重新搜索",
            "usb_authorize": "请解锁手机并允许这台电脑进行 USB 调试，然后重试",
            "adb_missing": "ADB 不可用，请安装 Android platform-tools 并检查权限",
            "usb_missing": "未检测到已授权的 USB 设备，请检查数据线和 USB 调试",
            "usb_choose": "请选择要连接的 USB 设备",
            "usb_busy": "已有 USB 连接，请先断开再试",
            "usb_mapping": "无法建立 USB 端口转发，请检查 ADB 连接或端口占用",
            "usb_failed": "USB 连接失败，请检查手机互联服务和授权，已连接的设备请先断开",
            "failed": "连接失败，请确认设备在线并已在手机上允许连接",
            "no_target": "未找到设备地址，请连接同一网络或使用扫码、USB 连接",
            "busy": "设备已连接或正在连接", "cancelled": "已取消本次连接", "timeout": "设备连接超时",
            "forget_busy": "请先断开该设备再删除配对记录", "forgotten": "已删除本机配对记录",
            "forget_failed": "删除配对记录失败，请重试",
        }
        hint = messages.get(status, "")
        devices = [d for d in event.get("usb", []) if isinstance(d, dict) and d.get("serial")] if status == "usb_choose" else []
        self._usb_serials = [str(d["serial"]) for d in devices]
        choices = [f"{d.get('model') or 'Android'} · {serial[-4:]}" for d, serial in zip(devices, self._usb_serials)]
        self.update(self.connectionChanged, connecting=status in ("connecting", "usb_confirm", "lan_confirm"),
                    connectionHint=hint, usbChoices=choices)
        if hint and not self.connecting:
            self.toast.emit(hint)

    @Slot(int)
    def connectDevice(self, index):
        if not 0 <= index < len(self._targets) or self.connected and not self.multiDevice:
            return
        target = self._targets[index]
        if self.connected and index < len(self.devices) and self.devices[index]["connected"]:
            if index == 0:
                return
            if self.castActive or self.expandActive or self.keyMouse.running:
                self.toast.emit("请先结束投屏或屏幕协同再切换设备")
                return
            self.command("select " + target)
            return
        command = "connect" if len(self._targets) == 1 and not self.multiDevice else "connect " + target
        if self.command(command):
            self.toast.emit("已发起连接，请在设备上确认")

    @Slot()
    def connectUsb(self):
        if self.connecting:
            return
        if self.command("connect usb"):
            self.toast.emit("正在检测已授权的 USB 设备")

    @Slot(int)
    def chooseUsb(self, index):
        if 0 <= index < len(self._usb_serials) and not self.connecting:
            self.command("connect usb " + self._usb_serials[index])

    @Slot(int, str, result=bool)
    def prepareDeviceAction(self, index, action):
        self._pending_device_action = None
        if action not in ("disconnect", "forget") or not 0 <= index < len(self.devices):
            return False
        if self.devices[index]["connected"] != (action == "disconnect"):
            return False
        if not self.multiDevice and action == "disconnect" and index == 0:
            self._pending_device_action = ("disconnect", self._active_device)
        elif self.multiDevice and index < len(self._targets):
            self._pending_device_action = (action, self._targets[index])
        return self._pending_device_action is not None

    @Slot()
    def confirmDeviceAction(self):
        pending, self._pending_device_action = self._pending_device_action, None
        if not pending:
            return
        action, target = pending
        if not self.multiDevice:
            if action == "disconnect" and self._active_device == target:
                self.disconnect()
            return
        if target not in self._targets:
            return
        index = self._targets.index(target)
        if self.devices[index]["connected"] != (action == "disconnect"):
            self.toast.emit("设备状态已变化，请重新选择")
            return
        self.command(f"peer {target} disconnect" if action == "disconnect" else "forget " + target)

    @Slot()
    def refreshDevices(self):
        if not self.running:
            self.restart()
        else:
            self.poll()
            if self.autoConnect and (self.multiDevice or not self.connected) and self.accountLoggedIn:
                self.command("senseless")
            self.toast.emit("已刷新设备列表")

    @Slot()
    def disconnect(self):
        self.command("disconnect")

    def _record_transfer(self, action, paths):
        records = [{"name": PurePosixPath(path).name, "action": action, "time": time.strftime("%H:%M"),
                    "label": self.deviceName, "status": "已提交，未确认", "state": "submitted",
                    "progress": -1, "cancel": False, "retry": False, "saved": False, "id": ""}
                   for path in paths]
        self.update(self.transfersChanged, transfers=(records + self.transfers)[:100])

    def peer_file_ready(self, peer):
        return peer in self._ready_peers

    def peer_album_ready(self, peer):
        return peer in self._album_peers and self.peer_file_ready(peer)

    def peer_upload_ready(self, peer):
        return self.peer_file_ready(peer) or peer in self._upload_peers

    @Slot(str, str)
    def transferAction(self, ident, action):
        try:
            if action == "locate":
                job = next((j for j in self.transfer_queue.jobs if j["id"] == ident and j["state"] == "done"), {})
                path = self.transfer_queue.local_file(job, allow_folder=True)
                if not path:
                    raise ValueError("找不到下载副本，文件可能已移动")
                # Reveal the file without launching any program associated with it.
                if not QProcess.startDetached("dolphin", ["--select", str(path)])[0]:
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
                return
            self.transfer_queue.act(ident, action)
        except (OSError, ValueError) as error:
            self.toast.emit(str(error))

    @staticmethod
    def preview_kind(name):
        suffix = Path(name).suffix.lower()
        if suffix in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".heic"):
            return "image"
        if suffix in (".mp4", ".mov", ".mkv", ".avi", ".webm", ".3gp", ".m4v"):
            return "video"
        if suffix in (".wav", ".aac", ".mp3", ".m4a", ".flac", ".ogg", ".opus"):
            return "audio"
        if suffix in (".txt", ".md", ".csv", ".log", ".json", ".xml"):
            return "text"
        return ""

    @Slot(str, result=bool)
    def canOpenFile(self, name):
        return bool(self.preview_kind(name) or Path(name).suffix.lower() in (
            ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf"))

    @Slot(str, result=bool)
    def canPreview(self, name):
        return bool(self.preview_kind(name))

    @Slot(int)
    def previewFile(self, index):
        if self.fileCategory == 1001 or not 0 <= index < len(self.files):
            return
        item = self.files[index]
        if self._phone_video.eligible(item):
            self._phone_video.start(item)
            return
        if not self._tracked:
            return
        if item["is_dir"] or not self.preview_kind(item["name"]):
            self.toast.emit("此类型暂不支持内置预览，可保存到电脑后查看")
            return
        try:
            self.transfer_queue.add("预览", [item["path"]])
            self.toast.emit("正在下载预览副本，可在传输记录中查看进度")
        except (OSError, ValueError) as error:
            self.toast.emit(str(error))

    @Slot(int, int, result=str)
    def fileThumbnail(self, index, revision):
        return self.thumbnails.get(index, revision)

    def transfer_finished(self, job):
        self._key_mouse.drop.completed(job)
        self._key_mouse.outbound.completed(job)
        action, state = job["action"], job["state"]
        if job.get("guarded"):
            self._edit_checks.finished(job)
        if state == "interrupted":
            if action == "编辑" and self.pending_edits.get(job["path"], {}).get("id") == job["id"]:
                del self.pending_edits[job["path"]]
                self._refresh_edit_summary()
            return
        if state == "done":
            self._support.record("sent" if action in ("回写", "导入", "投放应用") else "received")
        elif state != "cancelled":
            self._support.record("failed")
        if job["device"] != self._active_device or job.get("guarded") and state != "done":
            return
        if state == "done" and action in ("导入", "回写", "投放应用"):
            self._file_metadata.refresh()
        if action == "投放应用":
            if state == "done":
                self.toast.emit("手机已确认接收文件，投放结果请在手机端查看")
            elif state != "cancelled":
                self.toast.emit("投放未完成，请在手机支持的应用中重新拖入")
            return
        if action == "编辑":
            # Returning to the same phone after a device switch does not
            # restore a pending editor launch or an old write-back watch.
            pending = self.pending_edits.get(job["path"], {})
            if pending.get("id") != job["id"]:
                return
            del self.pending_edits[job["path"]]
            self._refresh_edit_summary()
            if not self.uploadReady:
                return
        if state != "done":
            if action == ALBUM_DOWNLOAD and state != "cancelled":
                self.toast.emit("相册未保存，请检查传输连接或刷新相册后重试")
            elif state == "unverified":
                self.toast.emit("未能验证手机传输证书，请在传输记录中选择“验证并重试”")
            elif state != "cancelled":
                self.toast.emit(f"{job['name']} 未确认完成，可在传输记录中重试")
            return
        if action in ("导入", "回写"):
            self.toast.emit(f"手机已确认接收 {job['name']}")
            if self.remotePath == job["target"] and not self.fileCategory and not self.searchWord:
                self.refreshFiles()
            return
        path = self.transfer_queue.local_file(job)
        if not path or action not in ("编辑", "预览"):
            return
        kind = self.preview_kind(path.name)
        if path.suffix.casefold() != Path(job["path"]).suffix.casefold():
            self.toast.emit("收到的文件类型发生变化，请前往接收目录确认")
            return
        try:
            if action == "预览" and kind:
                text = ""
                if kind == "text":
                    with path.open("rb") as f:
                        raw = f.read(262145)
                    text = raw[:262144].decode("utf-8-sig", "replace")
                    if len(raw) > 262144:
                        text += "\n…（仅预览前 256 KB）"
                self.previewReady.emit(kind, path.name, QUrl.fromLocalFile(str(path)).toString(), text)
            elif action == "编辑" and self.canOpenFile(path.name) and self.watch_local_edit(
                    path, job["path"], job["name"], pending.get("sourceTime"), pending.get("editPolicy")):
                if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                    self.watched_edits.pop(str(path), None)
                    self._refresh_edit_summary()
                    self.toast.emit("无法打开编辑器，请检查默认应用")
        except (OSError, ValueError) as error:
            self.toast.emit(str(error))

    @Slot(int)
    def download(self, index):
        self.downloadFiles([index])

    @Slot(int)
    def downloadRecent(self, index):
        if self.fileReady and 0 <= index < len(self.recentFiles):
            self._download_items([self.recentFiles[index]])

    @Slot(int, int)
    def verifyRecent(self, revision, index):
        if (not self.verifiedDownloadReady or self.fileReady or not self.managementReady
                or revision != self.recentRevision or not 0 <= index < len(self.recentFiles)
                or self.recentFiles[index].get("is_dir") or self._recent_session is not None):
            self.toast.emit("最近文件或设备状态已变化，请重新选择")
            return
        try:
            peer = self.active_file_device(verified_download=True)
            if self.transfer_queue.add("下载", [self.recentFiles[index]["path"]],
                                       device=peer.casefold(), verify_adb=True):
                self.toast.emit("正在验证手机传输证书")
        except (ValueError, OSError) as error:
            self.toast.emit(str(error))

    @Slot("QVariantList")
    def downloadFiles(self, indices):
        if not self.fileReady or not indices:
            return
        items = [self.files[i] for i in indices if type(i) is int and 0 <= i < len(self.files)]
        if any(item.get("bucket") for item in items):
            if any(item.get("photoCount", -1) > 10000 for item in items):
                self.toast.emit("相册超过一万项，请进入相册分批保存")
                return
            if (len(items) != len(indices) or self.fileCategory != 1 or self.albumName or self.searchWord
                    or self.loading or self.fileBusy
                    or any(not item.get("bucket") or not item.get("albumRoot")
                           or item.get("albumRoot") != item.get("path") or item.get("is_dir") is not True for item in items)):
                self.toast.emit("请选择有效相册，或进入相册选择图片")
                return
            try:
                if self.transfer_queue.add(ALBUM_DOWNLOAD, [item["path"] for item in items],
                                           buckets={item["path"]: item["bucket"] for item in items}):
                    self.toast.emit("已加入下载队列，仅保存相册中的图片")
            except (ValueError, OSError) as error:
                self.toast.emit(str(error))
            return
        if items:
            self._download_items(items)

    @Slot(int, int)
    def downloadVerified(self, index, revision):
        self.receiveVerified(index, revision, "下载")

    @Slot(int, int, str)
    def receiveVerified(self, index, revision, action):
        if (not self.verifiedDownloadReady or self.fileReady or self.loading or self.fileBusy
                or self.fileRevision != revision or not 0 <= index < len(self.files)
                or action not in ("下载", "预览", "编辑")
                or self.fileCategory == 1001 and not self.searchWord):
            self.toast.emit("文件列表或设备状态已变化，请重新选择文件")
            return
        item = self.files[index]
        folder = item.get("is_dir")
        if (type(folder) is not bool or folder and (action != "下载" or not self.verifiedFolderReady) or item.get("bucket")
                or not item.get("path") or PurePosixPath(item["path"]).name != item.get("name")):
            self.toast.emit("请重新选择一个可下载的项目")
            return
        try:
            if action == "编辑":
                self.queue_edit(item["path"], verify=True)
            elif self.transfer_queue.add(action, [item["path"]], folders={item["path"]} if folder else (), verify_adb=True):
                self.toast.emit("正在验证手机传输证书")
        except (OSError, ValueError) as error:
            self.toast.emit(str(error))

    def _download_items(self, items):
        paths = [item["path"] for item in items]
        try:
            if self._tracked:
                folders = {item["path"] for item in items if item.get("is_dir")}
                if self.transfer_queue.add("下载", paths, folders=folders):
                    self.toast.emit("已加入下载队列")
                return
            if paths and self.command(file_command("get", paths)):
                self._record_transfer("下载", paths)
                self.toast.emit("下载请求已提交，完成后可在接收目录打开")
        except (OSError, ValueError) as error:
            self.toast.emit(str(error))

    @Slot("QVariantList")
    def upload(self, urls):
        self.uploadTo(urls, "")

    @Slot(str, result=bool)
    def beginUpload(self, folder):
        self._upload_target = None
        if not self.uploadReady:
            self.toast.emit("手机文件传输服务尚未就绪")
            return False
        try:
            self._upload_target = self._listing_device().casefold(), self._selection, folder
            return True
        except ValueError as error:
            self.toast.emit(str(error))
            return False

    @Slot("QVariantList")
    def finishUpload(self, urls):
        target, self._upload_target = self._upload_target, None
        if not urls:
            return
        if not target or target[:2] != (self._active_device, self._selection):
            self.toast.emit("设备已切换，请重新选择要发送的文件")
            return
        self.uploadTo(urls, target[2])

    @Slot(result=bool)
    def beginDrop(self):
        self._drag_target = (self._active_device, self._selection) if self.uploadReady else None
        return self._drag_target is not None

    @Slot("QVariantList", str, result=bool)
    def finishDrop(self, urls, folder):
        return self.take_drop() and self.uploadTo(urls, folder)

    def take_drop(self):
        target, self._drag_target = self._drag_target, None
        if not target or not self.uploadReady or target != (self._active_device, self._selection):
            self.toast.emit("设备已切换，请重新拖入文件")
            return False
        return True

    @Slot("QVariantList", str, result=bool)
    def uploadTo(self, urls, folder):
        if not self.uploadReady:
            self.toast.emit("手机文件传输服务尚未就绪" if self.managementReady else "请先连接手机并授予文件访问权限")
            return False
        try:
            filenames = []
            for url in urls:
                parsed = QUrl(url) if not isinstance(url, QUrl) else url
                if not parsed.isLocalFile() or parsed.host() not in ("", "localhost") or not parsed.toLocalFile():
                    raise ValueError("请选择电脑上的本地文件")
                filename = Path(parsed.toLocalFile())
                if filename.is_symlink():
                    raise ValueError("请选择实际文件或文件夹，不能直接发送符号链接")
                filename = filename.resolve(strict=True)
                filenames.append(str(filename))
            if self._tracked or self.data["independentUpload"]:
                if self.transfer_queue.add("导入", filenames, folder):
                    self.toast.emit("已加入发送队列")
                    return True
            elif filenames and self.command(file_command("put", filenames)):
                self._record_transfer("导入", filenames)
                self.toast.emit("发送请求已提交，请等待手机完成接收")
                return True
        except (OSError, ValueError) as error:
            self.toast.emit(str(error))
        return False

    @Slot(bool)
    def setAutostart(self, enabled):
        try:
            desktop_integration.set_autostart(enabled)
        except (OSError, ValueError) as error:
            self.toast.emit(f"无法更改自动启动：{error}")
        self._autostart = desktop_integration.autostart_state()
        self.autostartChanged.emit()

    @Slot()
    def playConnectionSound(self):
        if self.attach:
            return
        command = desktop_integration.sound_command()
        if not command or not QProcess.startDetached(*command)[0]:
            from PySide6.QtWidgets import QApplication
            QApplication.beep()

    @Slot()
    def openDownloads(self):
        try:
            self.paths.downloads.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(self.downloadsUrl):
                self.toast.emit("无法打开接收目录")
        except OSError as error:
            self.toast.emit(f"无法打开接收目录：{error}")

    @Slot(QUrl, result=bool)
    def setDownloads(self, url):
        if (self.activeTransfers or self.pending_edits or self.watched_edits
                or self.remoteActive or self.remoteBusy or self.noteSearch.busy
                or self.noteSearch.downloads.busy):
            self.toast.emit("请先结束文件传输、编辑回写、便签请求和远控会话")
            return False
        try:
            if not url.isLocalFile() or url.host() not in ("", "localhost"):
                raise ValueError("请选择本地文件夹")
            # Migrate pre-directory history while it still points at the old folder.
            if self.transfer_queue.jobs:
                self.transfer_queue.save()
            self.paths = self.paths.with_downloads(Path(url.toLocalFile()))
        except (OSError, ValueError) as error:
            self.toast.emit(f"无法更改接收目录：{error}")
            return False
        self._remote_bridge.paths = self.paths
        self.downloadsChanged.emit()
        self.toast.emit("已更改接收目录，原有文件保留在原位置")
        return True

    @staticmethod
    def file_digest(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _refresh_edit_summary(self):
        self._edit_checks.refresh()
        count = len(self.watched_edits)
        names = [entry["name"] for entry in self.watched_edits.values()]
        label = ""
        if self._edit_checks.issues:
            label = f"{len(self._edit_checks.issues)} 个文件已暂停自动回写"
        elif count == 1:
            label = f"正在监听编辑回写：{names[0]}（保存后自动同步回手机）"
        elif count > 1:
            label = f"正在监听 {count} 个文件的编辑回写：{names[0]} 等"
        elif self.pending_edits:
            first = next(iter(self.pending_edits.values()))["name"]
            label = f"正在下载待编辑文件：{first}"
        self.update(self.editsChanged, watchedEditCount=count, watchedEditLabel=label)

    def watch_local_edit(self, local_path: Path, remote_path: str, name: str | None = None,
                         source_time=None, policy=None) -> bool:
        if local_path.is_symlink() or not local_path.is_file() or not self.canOpenFile(local_path.name):
            return False
        required = self._edit_checks.policy() if policy is None else policy
        stat = local_path.stat()
        entry = {
            "remote_path": remote_path,
            "name": name or PurePosixPath(remote_path).name or local_path.name,
            "mtime_ns": stat.st_mtime_ns,
            "ctime_ns": stat.st_ctime_ns,
            "size": stat.st_size,
            "sha256": None if required else self.file_digest(local_path),
        }
        self._edit_checks.start(local_path, entry, source_time, required)
        self.watched_edits[str(local_path)] = entry
        self._refresh_edit_summary()
        if entry.get("check"):
            self._edit_checks.tick()
        return True

    def check_edit_watches(self):
        now = time.monotonic()
        for remote_path, pending in list(self.pending_edits.items()):
            if pending.get("tracked"):
                continue
            local_path = pending["local_path"]
            if not local_path.is_symlink() and local_path.is_file():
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

        if not self.uploadReady:
            return
        self._edit_checks.tick()
        for key, entry in list(self.watched_edits.items()):
            if entry.get("check"):
                continue
            local_path = Path(key)
            if local_path.is_symlink():
                self.watched_edits.pop(key, None)
                self._refresh_edit_summary()
                self.toast.emit("编辑副本已变成符号链接，已停止回写")
                continue
            if not local_path.is_file():
                continue
            try:
                stat = local_path.stat()
            except OSError:
                continue
            if stat.st_mtime_ns == entry["mtime_ns"] and stat.st_size == entry["size"]:
                continue
            if stat.st_size == 0:
                # Editors may briefly truncate before writing a replacement.
                # A stable empty document is itself a valid saved edit.
                if entry.get("empty_mtime") != stat.st_mtime_ns:
                    entry.update(empty_mtime=stat.st_mtime_ns, empty_since=now)
                if now - entry["empty_since"] < 1.5:
                    continue
            else:
                entry.pop("empty_mtime", None)
                entry.pop("empty_since", None)
            try:
                new_hash = self.file_digest(local_path)
            except OSError:
                continue
            entry["mtime_ns"] = stat.st_mtime_ns
            entry["size"] = stat.st_size
            if new_hash == entry["sha256"]:
                continue
            try:
                if self._tracked or self.data["independentUpload"]:
                    sent = self.transfer_queue.add("回写", [str(local_path)], entry["remote_path"])
                else:
                    sent = self.command(edit_upload_command(str(local_path), entry["remote_path"]))
                if sent:
                    entry["sha256"] = new_hash
                    self.toast.emit(f"已提交回写：{entry['name']}")
            except (OSError, ValueError) as error:
                self.toast.emit(str(error))

    def queue_edit(self, remote_path, *, verify=False):
        self.active_file_device(upload=True)
        if not self.canOpenFile(remote_path):
            raise ValueError("此类型不支持自动打开，请下载后在接收目录查看")
        for local, entry in self.watched_edits.items():
            if entry["remote_path"] == remote_path and not Path(local).is_symlink() and Path(local).is_file():
                QDesktopServices.openUrl(QUrl.fromLocalFile(local))
                return
        if remote_path in self.pending_edits:
            return
        policy = self._edit_checks.policy()

        def registered(ids):
            mtime = next((source_time(row) for row in self.files if row.get("path") == remote_path), None)
            self.pending_edits[remote_path] = {"tracked": True, "name": PurePosixPath(remote_path).name,
                                               "id": ids[0], "sourceTime": mtime, "editPolicy": policy}
            self._refresh_edit_summary()

        self.transfer_queue.add("编辑", [remote_path], verify_adb=verify, on_queued=registered)

    @Slot(int)
    def editFile(self, index):
        if not self.fileReady:
            self.toast.emit("手机文件传输服务尚未就绪")
            return
        if not 0 <= index < len(self.data["files"]):
            return
        item = self.data["files"][index]
        if item["is_dir"]:
            self.toast.emit("请选择单个文件进行编辑回写")
            return
        remote_path = item["path"]
        name = PurePosixPath(remote_path).name or item["name"]
        if not self.canOpenFile(name):
            self.toast.emit("此类型不支持自动打开，请下载后在接收目录查看")
            return
        if self._tracked:
            try:
                self.queue_edit(remote_path)
            except (OSError, ValueError) as error:
                self.toast.emit(str(error))
            return
        local_path = self.paths.downloads / name
        if local_path.is_file() and not local_path.is_symlink():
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
        self._edit_checks.reset()
        for job in self.transfer_queue.jobs:
            if (job["action"] == "编辑" or job.get("guarded")) and job["device"] == self._active_device:
                self.transfer_queue.act(job["id"], "cancel")
        self.pending_edits.clear()
        self.watched_edits.clear()
        self._refresh_edit_summary()
        self.toast.emit("已停止文件编辑回写监听")

    @Slot(int)
    def openCopy(self, index):
        if 0 <= index < len(self.data["files"]):
            path = self.files[index]["path"]
            filename = (self.transfer_queue.lookup(path) if self._tracked or self.multiDevice
                        else self.paths.downloads / PurePosixPath(path).name)
            if filename and not self.canOpenFile(filename.name):
                self.toast.emit("此类型不支持自动打开，请前往接收目录查看")
            elif filename and not filename.is_symlink() and filename.is_file():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(filename)))
            else:
                self.toast.emit("请先下载此文件")

    @Slot(str, str, str, result=bool)
    def notificationAction(self, token, op, value):
        if (not self.connected or not self.notificationsOn or self.cast.game or self._notice_privacy.check()
                or (op != "close" and token in self._handled_notices)):
            return False
        command = phone_notifications.prepare(self.paths, self._active_device, self._selection,
                                              self.notifications, token, op, value, self.hideDetails)
        if not command:
            self.toast.emit("通知已变化或该操作不可用")
            return False
        if not self.command(command):
            return False
        if op != "close":
            self._handled_notices.add(token)
        if op in ("sms", "decline", "reply", "button"):
            self.toast.emit("已提交请求，请以手机上的结果为准")
        return True

    @Slot(str)
    def copy(self, text):
        QGuiApplication.clipboard().setText(text)
        self.toast.emit("已复制到电脑剪贴板")

    @Slot(bool, bool, bool)
    def setPreferences(self, clipboard, notifications, hide):
        if not notifications or hide:
            self.update(self.notificationsChanged, notifications=[])
        self.update(self.preferencesChanged, clipboardOn=clipboard, notificationsOn=notifications, hideDetails=hide)
        self.save_preferences()
        if self.data["connected"]:
            self.command("push_ability")

    @Slot(bool)
    def setHideWhileSharing(self, enabled):
        previous = self.hideWhileSharing
        self.update(self.preferencesChanged, hideWhileSharing=enabled)
        try:
            self.save_preferences()
        except (OSError, ValueError):
            self.update(self.preferencesChanged, hideWhileSharing=previous)
            self.toast.emit("保存失败，已恢复原来的通知设置")
        self._notice_privacy.check()

    def save_preferences(self):
        self.paths.save_preferences(clipboard=self.data["clipboardOn"], notifications=self.data["notificationsOn"],
                                    rich_clipboard=self.data["richClipboard"], app_relay=self.appRelay,
                                    image_clipboard=self.imageClipboard,
                                    hide_while_sharing=self.hideWhileSharing,
                                    file_reminders=self.data["fileReminders"],
                                    hide_details=self.data["hideDetails"], auto_connect=self.data["autoConnect"])

    @Slot(bool)
    def setAppRelay(self, enabled):
        self.update(self.preferencesChanged, appRelay=enabled)
        self.save_preferences()
        self._handoff.sync(self.paths.read_json("oplus-connectd-state.json", {}))

    @Slot(bool)
    def setRichClipboard(self, enabled):
        if self.clipboardOn or not enabled:
            self.update(self.preferencesChanged, richClipboard=enabled)
            self.save_preferences()

    @Slot(bool)
    def setImageClipboard(self, enabled):
        if self.clipboardOn or not enabled:
            self.update(self.preferencesChanged, imageClipboard=enabled)
            self.save_preferences()

    @Slot(bool)
    def setFileReminders(self, enabled):
        self.update(self.preferencesChanged, fileReminders=enabled)
        if not enabled:
            self._incoming_files.clear()
            self._incoming_files.reset()
        self.save_preferences()
        if self.connected:
            self.command("push_ability")

    @Slot(bool)
    def setAutoConnect(self, enabled):
        self.update(self.preferencesChanged, autoConnect=enabled)
        self.save_preferences()

    def _sync_account_state(self):
        account_session = self.account_store.load_session()
        self._search_history.check_account(account_session)
        self._note_search.check_account(account_session)
        self._assistant_web.check_account(account_session)
        self._assistant.check_account(account_session)
        self._gateway.check_account(account_session)
        self._assistant_pair.check_account(account_session)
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
        self._cast.start()

    @Slot()
    def stopMirror(self):
        if self.command("cast stop"):
            self.toast.emit("已停止手机投屏")

    @Slot(str)
    def setAudioMode(self, mode):
        if mode not in ("pc", "phone", "both") or not self._cast.options.save(audioMode=mode):
            return
        self.update(self.screenChanged, audioMode=mode)
        if self.data["connected"]:
            self._cast.update_audio(mode)

    @Slot(str)
    def setQualityMode(self, mode):
        if mode not in ("smooth", "standard", "hd", "uhd") or not self._cast.options.save(qualityMode=mode):
            return
        self.update(self.screenChanged, qualityMode=mode)
        if self.data["connected"]:
            self.command(f"quality {mode}")

    @Slot(int)
    def setFrameRate(self, fps):
        if not 15 <= fps <= 240 or not self._cast.options.save(frameRate=fps):
            return
        self.update(self.screenChanged, frameRate=fps)
        if self.data["connected"]:
            self.command(f"fps {fps}")

    @Slot(int)
    def startExpand(self, mode):
        if mode == 0:
            self.keyMouse.start()
            return
        if self.keyMouse.running:
            self.toast.emit("请先结束键鼠共享")
            return
        if not self.data["connected"]:
            self.toast.emit("请先连接手机后再启动屏幕镜像或扩展")
            return
        if self.castActive or self.cast.pending:
            self.toast.emit("请先结束手机投屏")
            return
        self.share.start(mode)

    @Slot()
    def openDisplaySettings(self):
        command = desktop_integration.display_settings_command()
        if not command or not QProcess.startDetached(command[0], command[1])[0]:
            self.toast.emit("请在系统显示设置中调整布局与方向")

    @Slot()
    def stopExpand(self):
        if self.keyMouse.running:
            self.keyMouse.stop()
            return
        self.share.stop()

    @Slot()
    def refreshRemoteStatus(self):
        self.last_remote_check = time.monotonic()
        self._remote_bridge.refresh()
        self._sync_remote_state()

    def _sync_remote_state(self):
        state, settings = self._remote_bridge.state, self._remote_bridge.values
        self._remote_paste.sync()
        transfer = state.get("transfer") or {}
        label = {"waiting": "等待手机接受", "preparing": "正在准备文件", "offered": "等待接收位置",
                 "sending": "发送中", "paused": "已暂停", "cancelled": "已取消", "done": "已发送",
                 "timeout": "确认超时", "failed": "发送失败", "rejected": "对方已拒绝",
                 "interrupted": "传输已中断"}.get(transfer.get("state"), "")
        if label and transfer.get("size"):
            label += f"   {self.format_size(transfer.get('bytes', 0))} / {self.format_size(transfer['size'])}"
        incoming = state.get("incoming") or {}
        received = {"checking": "正在校验续传文件", "receiving": "接收中", "cancelled": "已取消接收",
                    "done": "已保存到接收目录", "failed": "接收失败", "interrupted": "接收中断"}.get(
                        incoming.get("state"), "")
        if received and incoming.get("size"):
            received += f"   {self.format_size(incoming.get('bytes', 0))} / {self.format_size(incoming['size'])}"
        self.update(self.remoteChanged, remoteEnabled=settings["enabled"], remoteBusy=bool(state["busy"]),
                    remoteReady=bool(state["ready"]), remoteActive=bool(state["active"]),
                    remoteStatus=state["status"], remoteMessage=state["message"],
                    remoteDeviceCode=state["device_code"], remotePassword=settings["password"],
                    remoteAllowPassword=settings["allow_password"], remoteLockAfterEnd=settings["lock_after_end"],
                    remoteShare=settings["share_directory"], remoteClipboard=settings["clipboard"],
                    remoteUnlockPrompt=settings["unlock_prompt"],
                    remotePrivacyScreen=settings["privacy_screen"],
                    remoteFilesReady=bool(state["active"] and state.get("files_ready")),
                    remoteFileOnly=bool(state["active"] and state.get("file_only")),
                    remoteTransfer=label, remoteSending=bool(state["active"] and transfer.get("busy")),
                    remoteIncoming=received, remoteReceiving=bool(state["active"] and incoming.get("busy")),
                    remotePeer=state["peer_name"], remoteHistory=state["history"])

    @Slot(QUrl)
    def setRemoteShare(self, url):
        if self.remoteActive or self.remoteBusy or (not url.isEmpty() and not url.isLocalFile()):
            self.toast.emit("请先结束远控，再选择本地共享文件夹")
            return
        self._remote_bridge.configure(share_directory=url.toLocalFile())

    @Slot(bool)
    def setRemoteClipboard(self, enabled):
        if not self.remoteActive and not self.remoteBusy:
            self._remote_bridge.configure(clipboard=enabled)

    @Slot(bool)
    def setRemoteUnlockPrompt(self, enabled):
        if not self.remoteActive and not self.remoteBusy:
            self._remote_bridge.configure(unlock_prompt=enabled)

    @Slot(bool)
    def setRemotePrivacyScreen(self, enabled):
        if not self.remoteActive and not self.remoteBusy:
            self._remote_bridge.configure(privacy_screen=enabled)

    @Slot()
    def prepareRemoteSend(self):
        self._remote_send_session = self._remote_bridge.state["session"] if self.remoteFilesReady else ""

    @Slot("QVariantList")
    def sendRemoteFiles(self, urls):
        session, self._remote_send_session = self._remote_send_session, ""
        if not session or session != self._remote_bridge.state["session"] or not self.remoteFilesReady:
            self.toast.emit("远控连接已变化，请重新选择文件")
            return
        files = [QUrl(url).toLocalFile() for url in urls]
        if not 1 <= len(files) <= 64 or not all(files) or len(json.dumps(files, ensure_ascii=False).encode()) > 64000:
            self.toast.emit("请选择 1–64 个本地文件，路径过长时请分批发送")
            return
        if not self._remote_bridge.send("send_files", files=files, session=session):
            self.toast.emit("远控文件通道不可用")

    @Slot()
    def cancelRemoteSend(self):
        state = self._remote_bridge.state
        if self.remoteSending:
            self._remote_bridge.send("cancel_send", session=state["session"], task=state["transfer"].get("task"))

    @Slot()
    def cancelRemoteReceive(self):
        state = self._remote_bridge.state
        if self.remoteReceiving:
            self._remote_bridge.send("cancel_receive", session=state["session"], token=state["incoming"].get("token"))

    @Slot(bool)
    def setRemoteEnabled(self, enabled):
        self._remote_bridge.configure(enabled=enabled)

    @Slot(bool)
    def setRemoteAllowPassword(self, enabled):
        self._remote_bridge.configure(allow_password=enabled)

    @Slot(bool)
    def setRemoteLockAfterEnd(self, enabled):
        if not self.remoteActive and not self.remoteBusy:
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
        self._notice_privacy.shutdown()
        self._edit_checks.shutdown()
        self._file_watch.reset()
        self._nearby.stop()
        self._phone_video.stop()
        self._search.clear()
        self._note_search.shutdown()
        self._phone_paste.clear()
        self._desktop_files.release()
        self._cast.clear()
        self._key_mouse.stop()
        self._share.shutdown()
        self._remote_paste.shutdown()
        self.transfer_queue.interrupt()
        self._recent_timeout.stop()
        self._assistant_web.close()
        self._assistant.shutdown()
        self._gateway.shutdown()
        self._assistant_pair.shutdown()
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

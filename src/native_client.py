#!/usr/bin/env python3
"""Chinese Qt desktop client for the native Rust O+ Connect backend."""
from pathlib import Path, PurePosixPath
import argparse
import fcntl
import json
import os
import socket
import sys
import time

from PySide6.QtCore import QProcess, QProcessEnvironment, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QHeaderView,
    QInputDialog, QLabel, QLineEdit, QListWidget, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QStackedWidget, QSystemTrayIcon, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget, QFileDialog,
)

from native_backend import (
    NativePaths, PHONE_INBOX, PHONE_ROOT, command_output, detect_interfaces, file_command,
    file_list_request, normalize_file_response, send_control,
)


def size_text(value: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return ""


class NativeWindow(QMainWindow):
    def __init__(self, paths: NativePaths, *, smoke_test: bool = False):
        super().__init__()
        self.paths = paths
        self.smoke_test = smoke_test
        self.connected = False
        self.peer_id = ""
        self.file_ready = False
        self.restart_pending = False
        self.file_requests = {}
        self.file_items = []
        self.page_number = 1
        self.list_pending = False
        self.list_deadline = 0.0
        self.notice_snapshot = None
        self.svg_stamp = 0
        self.oshare_buffer = bytearray()
        self.log_file = None
        self.setWindowTitle("OPPO 互联 · Linux 原生实验版")
        self.setWindowIcon(QIcon.fromTheme("smartphone"))
        self.resize(1080, 740)
        self.setMinimumSize(860, 620)

        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self.read_backend_output)
        self.process.finished.connect(self.backend_finished)
        self.process.errorOccurred.connect(self.backend_error)
        self.oshare = QLocalSocket(self)
        self.oshare.readyRead.connect(self.read_oshare)
        self.oshare.disconnected.connect(self.oshare_disconnected)

        outer = QWidget()
        self.setCentralWidget(outer)
        row = QHBoxLayout(outer)
        self.navigation = QListWidget()
        self.navigation.addItems(["设备连接", "手机文件", "通知", "剪贴板", "便签云服务", "设置", "运行日志"])
        self.navigation.setFixedWidth(155)
        row.addWidget(self.navigation)
        body = QVBoxLayout()
        row.addLayout(body, 1)
        self.status = QLabel("正在启动原生连接服务…")
        self.status.setStyleSheet("font-size: 17px; font-weight: 600; padding: 10px 2px;")
        body.addWidget(self.status)
        self.pages = QStackedWidget()
        body.addWidget(self.pages, 1)
        self.navigation.currentRowChanged.connect(self.pages.setCurrentIndex)

        self.build_connection_page()
        self.build_files_page()
        self.build_notifications_page()
        self.build_clipboard_page()
        self.build_notes_page()
        self.build_settings_page()
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setMaximumBlockCount(600)
        self.pages.addWidget(self.logs)
        self.navigation.setCurrentRow(0)
        self.statusBar().showMessage("Linux 原生实验版 · 手机功能正在联调")

        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        menu = QMenu(self)
        menu.addAction("打开 OPPO 互联", self.show_window)
        menu.addAction("打开接收目录", self.open_downloads)
        menu.addSeparator()
        menu.addAction("退出并停止连接服务", QApplication.instance().quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: self.show_window()
                                    if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        self.tray.setToolTip("OPPO 互联 · 等待连接")
        if QSystemTrayIcon.isSystemTrayAvailable() and not smoke_test:
            self.tray.show()

        self.timer = QTimer(self)
        self.timer.setInterval(700)
        self.timer.timeout.connect(self.poll_backend)
        self.timer.start()
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        QTimer.singleShot(0, self.start_backend)

    def page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(12)
        self.pages.addWidget(page)
        return page, layout

    def button(self, label, action):
        button = QPushButton(label)
        button.clicked.connect(action)
        return button

    def build_connection_page(self):
        _, layout = self.page()
        form = QFormLayout()
        self.interfaces = detect_interfaces()
        self.networks = QComboBox()
        for interface in self.interfaces:
            self.networks.addItem(f"{interface.ssid or interface.name} · {interface.address}", interface)
        self.computer_name = QLineEdit(socket.gethostname())
        form.addRow("局域网", self.networks)
        form.addRow("电脑名称", self.computer_name)
        layout.addLayout(form)
        row = QHBoxLayout()
        self.qr = QSvgWidget()
        self.qr.setFixedSize(360, 360)
        row.addWidget(self.qr)
        text = QLabel("让手机与电脑连接同一局域网。\n\n在手机互联功能中打开扫一扫，扫描左侧二维码，并在手机上确认连接。\n\n首次配对通过局域网完成。")
        text.setWordWrap(True)
        row.addWidget(text, 1)
        layout.addLayout(row)
        self.device_label = QLabel("尚未配对设备")
        self.device_label.setWordWrap(True)
        layout.addWidget(self.device_label)
        controls = QHBoxLayout()
        controls.addWidget(self.button("应用设置并重启服务", self.restart_backend))
        self.reconnect_button = self.button("重连已配对设备", lambda: self.send_command("connect"))
        controls.addWidget(self.reconnect_button)
        self.disconnect_button = self.button("断开连接", lambda: self.send_command("disconnect"))
        controls.addWidget(self.disconnect_button)
        layout.addLayout(controls)
        layout.addStretch()

    def build_files_page(self):
        _, layout = self.page()
        controls = QHBoxLayout()
        controls.addWidget(self.button("上级目录", self.parent_directory))
        self.remote_path = QLineEdit(PHONE_ROOT)
        self.remote_path.returnPressed.connect(self.refresh_files)
        controls.addWidget(self.remote_path, 1)
        self.refresh_button = self.button("刷新", self.refresh_files)
        controls.addWidget(self.refresh_button)
        layout.addLayout(controls)
        self.files_hint = QLabel("连接手机后浏览文件；手机可能要求授予文件访问权限。")
        self.files_hint.setWordWrap(True)
        layout.addWidget(self.files_hint)
        self.files = QTableWidget(0, 3)
        self.files.setHorizontalHeaderLabels(["名称", "类型", "大小"])
        self.files.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.files.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.files.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.files.itemDoubleClicked.connect(self.open_remote_item)
        layout.addWidget(self.files, 1)
        controls = QHBoxLayout()
        self.download_button = self.button("下载选中项", self.download_selected)
        self.upload_button = self.button("发送电脑文件", self.upload_files)
        self.open_copy_button = self.button("打开下载副本", self.open_downloaded_copy)
        controls.addWidget(self.download_button)
        controls.addWidget(self.upload_button)
        controls.addWidget(self.open_copy_button)
        controls.addWidget(self.button("打开接收目录", self.open_downloads))
        layout.addLayout(controls)
        pagination = QHBoxLayout()
        self.previous_button = self.button("上一页", lambda: self.change_page(-1))
        self.next_button = self.button("下一页", lambda: self.change_page(1))
        self.page_label = QLabel("第 1 页")
        pagination.addWidget(self.previous_button)
        pagination.addWidget(self.page_label)
        pagination.addWidget(self.next_button)
        pagination.addStretch()
        layout.addLayout(pagination)
        self.previous_button.setEnabled(False)
        self.next_button.setEnabled(False)

    def build_notifications_page(self):
        _, layout = self.page()
        label = QLabel("手机通知会显示在 KDE 通知中心。手机撤回通知时，会同步关闭电脑上的对应通知。")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.notifications = QTableWidget(0, 3)
        self.notifications.setHorizontalHeaderLabels(["应用", "标题", "内容"])
        self.notifications.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.notifications.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.notifications.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.notifications, 1)
        controls = QHBoxLayout()
        controls.addWidget(self.button("关闭选中通知", self.dismiss_notification))
        controls.addWidget(self.button("回复选中通知", self.reply_notification))
        controls.addStretch()
        layout.addLayout(controls)

    def build_clipboard_page(self):
        _, layout = self.page()
        label = QLabel("开启同步并连接后，在电脑或手机复制文字、PNG 图片，会同步到另一端。\n\n你也可以在下方输入文字，再复制到电脑剪贴板进行测试。")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.clipboard_text = QPlainTextEdit()
        self.clipboard_text.setPlaceholderText("输入要复制的文字")
        layout.addWidget(self.clipboard_text, 1)
        layout.addWidget(self.button("复制到电脑剪贴板", self.copy_text))

    def build_notes_page(self):
        _, layout = self.page()
        label = QLabel("便签云同步正在接入。官方网页需要登录 OPPO 账号，当前尚未验证账号登录和自动同步。")
        label.setWordWrap(True)
        layout.addWidget(label)
        layout.addWidget(self.button("在浏览器打开官方便签网页", lambda: QDesktopServices.openUrl(
            QUrl("https://owork-api-cn.oppo.com/desknote/index.html"))))
        layout.addStretch()

    def build_settings_page(self):
        _, layout = self.page()
        self.clipboard_toggle = QCheckBox("同步剪贴板")
        self.notification_toggle = QCheckBox("同步手机通知")
        self.hide_details_toggle = QCheckBox("隐藏通知详细内容")
        preferences = {}
        try:
            preferences = json.loads((self.paths.config / "config.json").read_text()).get("castScreenSettingMap", {}).get("linux", {})
        except (OSError, ValueError):
            pass
        for widget, key, default in ((self.clipboard_toggle, "peerClipboardOn", True),
                                     (self.notification_toggle, "peerNoticeOn", True),
                                     (self.hide_details_toggle, "isHideNotifications", False)):
            widget.setChecked(preferences.get(key, default))
            widget.toggled.connect(self.save_preferences)
            layout.addWidget(widget)
        label = QLabel("更改同步设置会自动保存。\n\n关闭窗口后可通过托盘重新打开；在托盘菜单中选择退出可停止后台连接服务。")
        label.setWordWrap(True)
        layout.addWidget(label)
        layout.addWidget(self.button("打开日志目录", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.paths.log.parent)))))
        layout.addStretch()

    def save_preferences(self):
        self.paths.save_preferences(clipboard=self.clipboard_toggle.isChecked(),
                                    notifications=self.notification_toggle.isChecked(),
                                    hide_details=self.hide_details_toggle.isChecked())

    def start_backend(self):
        self.restart_pending = False
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        interface = self.networks.currentData()
        if not interface:
            self.status.setText("没有找到可用的局域网网卡，请连接 Wi-Fi 或以太网。")
            return
        if not self.paths.binary.is_file():
            self.status.setText("原生后端尚未构建，请运行 scripts/build-native.sh。")
            return
        for filename in ("oplus-connectd-state.json", "oplus-connectd-files.json", "oplus-connectd-qr.svg",
                         "oplus-connectd-capabilities.json", "oplus-connectd-notifs.json"):
            (self.paths.runtime / filename).unlink(missing_ok=True)
        self.file_ready = False
        self.peer_id = ""
        self.connected = False
        self.svg_stamp = 0
        self.notice_snapshot = None
        self.file_requests.clear()
        self.list_pending = False
        self.oshare.abort()
        self.oshare_buffer.clear()
        self.save_preferences()
        if self.log_file:
            self.log_file.close()
        self.log_file = self.paths.log.open("a", buffering=1)
        self.paths.log.chmod(0o600)
        self.log_file.write(f"\n--- Native session {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        environment = QProcessEnvironment()
        for key, value in self.paths.environment().items():
            environment.insert(key, value)
        environment.insert("NO_COLOR", "1")
        self.process.setProcessEnvironment(environment)
        self.process.start(str(self.paths.binary), self.paths.arguments(interface, self.computer_name.text().strip() or socket.gethostname()))
        self.status.setText("正在启动原生服务并生成连接二维码…")

    def restart_backend(self):
        if self.process.state() == QProcess.ProcessState.NotRunning:
            self.start_backend()
            return
        self.restart_pending = True
        self.process.terminate()
        QTimer.singleShot(2000, self.kill_stopping_backend)

    def kill_stopping_backend(self):
        if self.restart_pending and self.process.state() != QProcess.ProcessState.NotRunning:
            self.process.kill()

    def backend_finished(self, code, _status):
        self.connected = False
        self.file_ready = False
        self.oshare.abort()
        if self.restart_pending:
            QTimer.singleShot(0, self.start_backend)
        else:
            self.status.setText(f"原生连接服务已停止（退出码 {code}），详情见运行日志。")
        self.update_controls()

    def backend_error(self, _error):
        self.status.setText(f"原生服务启动失败：{self.process.errorString()}")

    def read_backend_output(self):
        data = bytes(self.process.readAllStandardOutput()).decode("utf-8", errors="replace")
        if self.log_file:
            self.log_file.write(data)
        # The terminal QR uses many lines; the SVG on the connection page is the readable version.
        useful = "\n".join(line for line in data.splitlines() if "█" not in line and "▀" not in line and "▄" not in line)
        if useful.strip():
            self.logs.appendPlainText(useful.rstrip())

    def poll_backend(self):
        running = self.process.state() == QProcess.ProcessState.Running
        if not running:
            self.update_controls()
            return
        state = self.paths.read_json("oplus-connectd-state.json", {})
        previous = self.connected
        previous_ready = self.file_ready
        self.connected = bool(state.get("connected"))
        self.peer_id = state.get("device_id", "") or self.peer_id
        capabilities = self.paths.read_json("oplus-connectd-capabilities.json", {})
        self.file_ready = self.connected and (self.file_ready or bool(capabilities.get("file_ready")))
        if self.connected:
            self.status.setText(f"已连接手机 · {state.get('peer', '')}")
        else:
            self.status.setText("等待手机连接 · 请扫描下方二维码")
            self.file_ready = False
        self.tray.setToolTip("OPPO 互联 · " + ("已连接" if self.connected else "等待连接"))
        try:
            stamp = (self.paths.runtime / "oplus-connectd-qr.svg").stat().st_mtime_ns
            if stamp != self.svg_stamp:
                self.qr.load(str(self.paths.runtime / "oplus-connectd-qr.svg"))
                self.svg_stamp = stamp
        except OSError:
            pass
        try:
            paired = json.loads((self.paths.config / "paired_devices.json").read_text()).get("devices", {})
        except (OSError, ValueError):
            paired = {}
        self.device_label.setText("已配对：" + "、".join(item.get("device_name", key) for key, item in paired.items())
                                  if paired else "尚未配对设备")
        self.reconnect_button.setEnabled(bool(paired))
        if self.oshare.state() == QLocalSocket.LocalSocketState.UnconnectedState:
            if (self.paths.runtime / "oplus-connectd-oshare.sock").exists():
                self.oshare.connectToServer(str(self.paths.runtime / "oplus-connectd-oshare.sock"))
        notices = self.paths.read_json("oplus-connectd-notifs.json", []) if self.connected else []
        if notices != self.notice_snapshot:
            self.notice_snapshot = notices
            self.render_notifications(notices)
        if self.list_pending and time.monotonic() > self.list_deadline:
            self.list_pending = False
            self.file_requests.clear()
            self.files_hint.setText("文件列表请求超时，请确认手机已允许文件访问后重试。")
        self.update_controls()
        if self.connected and not previous:
            self.statusBar().showMessage("连接认证已完成，等待手机文件服务就绪。", 8000)
        if self.file_ready and (not previous_ready or not previous):
            QTimer.singleShot(200, self.refresh_files)

    def update_controls(self):
        available = self.connected and self.file_ready and not self.list_pending
        for button in (self.download_button, self.upload_button, self.refresh_button):
            button.setEnabled(available)
        self.open_copy_button.setEnabled(bool(self.file_items))
        self.disconnect_button.setEnabled(self.connected)

    def send_command(self, command):
        try:
            send_control(self.paths, command)
            self.statusBar().showMessage("请求已发送。", 5000)
            return True
        except (OSError, ValueError) as error:
            self.statusBar().showMessage(f"请求失败：{error}", 10000)
            return False

    def oshare_disconnected(self):
        self.oshare_buffer.clear()

    def read_oshare(self):
        self.oshare_buffer.extend(bytes(self.oshare.readAll()))
        while b"\n" in self.oshare_buffer:
            raw, _, remaining = self.oshare_buffer.partition(b"\n")
            self.oshare_buffer = bytearray(remaining)
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("api") == "init.connected":
                self.file_ready = bool(message.get("result"))
            request = self.file_requests.pop(message.get("sessionId"), None)
            if not request:
                continue
            self.list_pending = False
            path, page = request
            try:
                items = normalize_file_response(message, path)
            except ValueError as error:
                self.files_hint.setText(str(error))
                continue
            self.page_number = page
            self.remote_path.setText(path)
            self.render_files(items)
            self.files_hint.setText(f"{len(items)} 项 · 双击目录进入；文件可下载到电脑。")
            self.page_label.setText(f"第 {page} 页")
            self.previous_button.setEnabled(page > 1)
            self.next_button.setEnabled(len(items) >= 200)
        self.update_controls()

    def refresh_files(self, *, page=1):
        if not self.connected or not self.file_ready:
            self.files_hint.setText("等待手机连接并允许文件访问。")
            return
        if self.oshare.state() != QLocalSocket.LocalSocketState.ConnectedState:
            self.files_hint.setText("文件通道正在连接，请稍后刷新。")
            return
        path = self.remote_path.text().strip() or PHONE_ROOT
        try:
            request = file_list_request(self.peer_id, path, page)
        except ValueError as error:
            self.files_hint.setText(str(error))
            return
        self.file_requests.clear()
        self.file_requests[request["sessionId"]] = (path, page)
        self.oshare.write((json.dumps(request, ensure_ascii=False) + "\n").encode())
        self.list_pending = True
        self.list_deadline = time.monotonic() + 15
        self.files_hint.setText("正在读取手机目录…")
        self.update_controls()

    def change_page(self, delta):
        self.refresh_files(page=max(1, self.page_number + delta))

    def parent_directory(self):
        current = PurePosixPath(self.remote_path.text() or PHONE_ROOT)
        self.remote_path.setText(str(current.parent))
        self.refresh_files()

    def render_files(self, items):
        self.file_items = sorted(items, key=lambda item: (not item["is_dir"], item["name"].casefold()))
        self.files.setRowCount(len(self.file_items))
        for row, item in enumerate(self.file_items):
            self.files.setItem(row, 0, QTableWidgetItem(item["name"]))
            self.files.setItem(row, 1, QTableWidgetItem("文件夹" if item["is_dir"] else "文件"))
            self.files.setItem(row, 2, QTableWidgetItem("" if item["is_dir"] else size_text(item["size"])))

    def selected_files(self):
        rows = sorted({index.row() for index in self.files.selectedIndexes()})
        return [self.file_items[row] for row in rows]

    def open_remote_item(self, item):
        entry = self.file_items[item.row()]
        if entry["is_dir"]:
            self.remote_path.setText(entry["path"])
            self.refresh_files()
        else:
            self.download_selected()

    def download_selected(self):
        selected = self.selected_files()
        if selected and self.send_command(file_command("get", [item["path"] for item in selected])):
            self.statusBar().showMessage("下载请求已发送；接收完成后可在接收目录打开文件。", 10000)

    def upload_files(self):
        filenames, _ = QFileDialog.getOpenFileNames(self, "选择发送到手机的文件")
        if filenames and self.send_command(file_command("put", filenames)):
            self.statusBar().showMessage(f"发送请求已提交；手机接收目录为 {PHONE_INBOX}。", 12000)

    def open_downloaded_copy(self):
        for item in self.selected_files():
            path = self.paths.downloads / PurePosixPath(item["path"]).name
            if path.is_file():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
            else:
                self.statusBar().showMessage("请先下载文件，接收完成后再打开。", 7000)

    def open_downloads(self):
        self.paths.downloads.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.paths.downloads)))

    def render_notifications(self, notices):
        self.notifications.setRowCount(len(notices))
        for row, notice in enumerate(notices):
            for column, key in enumerate(("app", "title", "body")):
                item = QTableWidgetItem(str(notice.get(key, "")))
                item.setData(Qt.ItemDataRole.UserRole, notice.get("id"))
                self.notifications.setItem(row, column, item)

    def selected_notification_id(self):
        row = self.notifications.currentRow()
        item = self.notifications.item(row, 0) if row >= 0 else None
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def dismiss_notification(self):
        identifier = self.selected_notification_id()
        if identifier:
            self.send_command(f"dismiss {int(identifier)}")

    def reply_notification(self):
        identifier = self.selected_notification_id()
        if not identifier:
            return
        text, accepted = QInputDialog.getText(self, "回复手机通知", "回复内容（应用需支持通知回复）")
        if accepted and text.strip():
            self.send_command(f"reply {int(identifier)} {text.strip()}")

    def copy_text(self):
        QApplication.clipboard().setText(self.clipboard_text.toPlainText())
        self.statusBar().showMessage("已复制到电脑剪贴板。", 5000)

    def show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        if self.tray.isVisible() and not self.smoke_test:
            self.hide()
            event.ignore()
        else:
            event.accept()

    def shutdown(self):
        self.timer.stop()
        self.restart_pending = False
        self.oshare.abort()
        if self.process.state() != QProcess.ProcessState.NotRunning:
            self.process.terminate()
            if not self.process.waitForFinished(2500):
                self.process.kill()
                self.process.waitForFinished(1000)
        if self.log_file:
            self.log_file.close()
            self.log_file = None


def main():
    parser = argparse.ArgumentParser(description="OPPO 互联 Linux 原生实验版")
    parser.add_argument("--send", nargs="+", metavar="FILE", help="通过已运行的原生服务发送文件")
    parser.add_argument("--smoke-test", action="store_true", help="启动并在 6 秒后验证界面与本地通道，然后退出")
    parser.add_argument("--screenshot", type=Path, help="验证时保存界面截图")
    arguments = parser.parse_args()
    paths = NativePaths.default()
    paths.prepare()
    if arguments.send:
        try:
            filenames = [str(Path(filename).expanduser().resolve(strict=True)) for filename in arguments.send]
            send_control(paths, file_command("put", filenames))
        except (OSError, ValueError) as error:
            command_output(["notify-send", "-a", "OPPO 互联", "文件发送请求失败", str(error)])
            raise SystemExit(f"发送请求失败：{error}")
        command_output(["notify-send", "-a", "OPPO 互联", "文件发送请求已提交", "请等待手机完成接收。"])
        print("文件发送请求已提交。")
        return
    lock = (paths.runtime / "client.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("原生客户端已经在运行，请通过托盘打开。")
    app = QApplication([sys.argv[0]])
    app.setApplicationName("oppo-connect-linux")
    app.setApplicationDisplayName("OPPO 互联")
    app.setDesktopFileName("oppo-connect-linux")
    window = NativeWindow(paths, smoke_test=arguments.smoke_test)
    window.show()
    result = {"success": False}
    if arguments.smoke_test:
        def finish():
            result.update({"success": window.process.state() == QProcess.ProcessState.Running,
                           "qr_ready": window.svg_stamp > 0,
                           "oshare_socket": window.oshare.state() == QLocalSocket.LocalSocketState.ConnectedState,
                           "status": window.status.text(), "network": window.networks.currentText()})
            result["control_socket"] = window.send_command("help")
            result["success"] &= result["qr_ready"] and result["oshare_socket"] and result["control_socket"]
            if arguments.screenshot:
                arguments.screenshot.parent.mkdir(parents=True, exist_ok=True)
                window.grab().save(str(arguments.screenshot))
            print(json.dumps(result, ensure_ascii=False), flush=True)
            app.quit()
        QTimer.singleShot(6000, finish)
    code = app.exec()
    if arguments.smoke_test and not result["success"]:
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()

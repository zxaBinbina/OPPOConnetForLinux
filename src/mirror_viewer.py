#!/usr/bin/env python3
"""Lightweight Qt + GStreamer viewer for native O+ Connect phone screen mirroring."""
from __future__ import annotations

from pathlib import Path
import argparse
import fcntl
import json
import signal
import socket
import os
import tempfile
import sys
import threading
import time

from PySide6.QtCore import Qt, QTimer, Signal, QRectF, QBuffer, QIODevice, QEvent
from PySide6.QtGui import QIcon, QImage, QPainter, QKeySequence, QShortcut, QTransform
from PySide6.QtNetwork import QLocalServer
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_backend import NativePaths, PROJECT_ROOT, save_private_json, send_control
from cast_controller import INSTANCE, viewer_socket
from cast_decoder import Gst, H264SocketDecoder, HARDWARE
from cast_preferences import config_file, load_preferences
from cast_window import WindowPlacement
import cast_drop
from cast_drop_dialog import DropDialog

KEY_MAP = {
    Qt.Key.Key_Return: 66,
    Qt.Key.Key_Enter: 66,
    Qt.Key.Key_Backspace: 67,
    Qt.Key.Key_Delete: 112,
    Qt.Key.Key_Escape: 4,
    Qt.Key.Key_Tab: 61,
    Qt.Key.Key_Space: 62,
    Qt.Key.Key_Left: 21,
    Qt.Key.Key_Right: 22,
    Qt.Key.Key_Up: 19,
    Qt.Key.Key_Down: 20,
    Qt.Key.Key_Home: 3,
}


def map_widget_to_phone(x: float, y: float, widget_w: int, widget_h: int, frame_w: int, frame_h: int, rotation: int = 0, phone_rotation: int | None = None) -> tuple[int, int] | None:
    """Map pointer coordinates inside a letterboxed video widget onto phone pixel coordinates."""
    if widget_w <= 0 or widget_h <= 0 or frame_w <= 0 or frame_h <= 0:
        return None
    rotation %= 4
    display_w, display_h = (frame_h, frame_w) if rotation % 2 else (frame_w, frame_h)
    scale = min(widget_w / display_w, widget_h / display_h)
    draw_w = display_w * scale
    draw_h = display_h * scale
    off_x = (widget_w - draw_w) / 2.0
    off_y = (widget_h - draw_h) / 2.0
    if x < off_x or x > off_x + draw_w or y < off_y or y > off_y + draw_h:
        return None
    px = int(round((x - off_x) / scale))
    py = int(round((y - off_y) / scale))
    # ColorOS UIBC expects coordinates in the phone's current display
    # orientation. Only undo an additional manual viewer rotation.
    phone_rotation = rotation if phone_rotation is None else phone_rotation % 4
    relative_rotation = (phone_rotation - rotation) % 4
    if relative_rotation == 1:
        px, py = display_h - 1 - py, px
    elif relative_rotation == 2:
        px, py = display_w - 1 - px, display_h - 1 - py
    elif relative_rotation == 3:
        px, py = py, display_w - 1 - px
    phone_w, phone_h = (frame_h, frame_w) if phone_rotation % 2 else (frame_w, frame_h)
    return max(0, min(phone_w - 1, px)), max(0, min(phone_h - 1, py))


class MirrorCanvas(QWidget):
    frameReady = Signal(QImage)
    orientationChanged = Signal(int)

    def __init__(self, paths: NativePaths, cid: int = 0, parent=None, *, instance=""):
        super().__init__(parent)
        self.paths = paths
        self.cid = cid
        self.instance = instance
        self.covered = False
        self.image: QImage | None = None
        self.frame_w = 1220
        self.frame_h = 2712
        self.dragging = False
        self._drag_origin = None
        self._last_move_ts = 0.0
        self._last_touch = None
        self.rotation = 0
        self.device_rotation = 0
        self.rotation_offset = 0
        self.presented_frames = 0
        self.latest_frame_age_ms = 0.0
        self._frame_lock = threading.Lock()
        self._pending_frame = None
        self.setMinimumSize(240, 240)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.frameReady.connect(self._on_frame)
        self._frame_timer = QTimer(self)
        self._frame_timer.setInterval(4)
        self._frame_timer.timeout.connect(self._present_latest)
        self._frame_timer.start()
        self._rotation_timer = QTimer(self)
        self._rotation_timer.timeout.connect(self._read_rotation)
        self._rotation_timer.start(100)

    def submit_frame(self, img: QImage):
        # Called by GStreamer's streaming thread. Keep only the newest decoded
        # frame; queueing a Qt signal per frame can build seconds of stale images.
        with self._frame_lock:
            self._pending_frame = (img, time.monotonic())

    def _present_latest(self):
        with self._frame_lock:
            pending, self._pending_frame = self._pending_frame, None
        if pending is not None and not self.covered:
            img, received = pending
            self.latest_frame_age_ms = (time.monotonic() - received) * 1000
            self._on_frame(img)
            self.presented_frames += 1

    def _read_rotation(self):
        try:
            covered = (self.paths.runtime / f"privacy-{self.cid}.flag").read_bytes().strip() != b"0"
        except FileNotFoundError:
            covered = False
        except OSError:
            covered = True
        if covered != self.covered:
            self.covered = covered
            self.dragging = False
            self._drag_origin = None
            self._last_touch = None
            self.image = None
            with self._frame_lock:
                self._pending_frame = None
            self.update()
        try:
            path = self.paths.runtime / f"oplus-connectd-rotation-{self.cid}.flag"
            # Compatibility with the running backend before its next restart.
            if not path.exists():
                path = Path(f"/tmp/oplus-connect-rotation-{self.cid}.flag")
            rotation = int(path.read_text().strip()) % 4
        except (OSError, ValueError):
            rotation = 0
        self.device_rotation = rotation
        self._apply_rotation()

    def _apply_rotation(self):
        # Android Surface rotation describes the display, so undo it to orient
        # the portrait encoder's image correctly on the computer.
        rotation = (-self.device_rotation + self.rotation_offset) % 4
        if rotation != self.rotation:
            self.rotation = rotation
            self.orientationChanged.emit(self.rotation)
            self.update()

    def rotate_picture(self, quarter_turns: int):
        self.rotation_offset = (self.rotation_offset + quarter_turns) % 4
        self._apply_rotation()

    def reset_rotation(self):
        self.rotation_offset = 0
        self._apply_rotation()

    def _on_frame(self, img: QImage):
        if self.covered:
            return
        self.image = img
        self.frame_w = img.width()
        self.frame_h = img.height()
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if self.covered or not self.image or self.image.isNull():
            painter.setPen(Qt.GlobalColor.lightGray)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                             "手机已保护当前内容" if self.covered else "等待手机投屏视频流...\n请在手机端确认允许投屏")
            return
        display_w, display_h = (self.frame_h, self.frame_w) if self.rotation % 2 else (self.frame_w, self.frame_h)
        scale = min(self.width() / display_w, self.height() / display_h)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.translate(self.width() / 2, self.height() / 2)
        painter.rotate(90 * self.rotation)
        painter.scale(scale, scale)
        painter.drawImage(QRectF(-self.frame_w / 2, -self.frame_h / 2, self.frame_w, self.frame_h), self.image)

    def send(self, command):
        if self.covered and command.startswith(("touch ", "key ", "mtouch ")):
            return
        send_control(self.paths, f"window {self.instance} {command}" if self.instance else command)

    def _send_touch(self, action: str, pos):
        if self.image is None:
            return False
        phone_rotation = -self.device_rotation % 4
        w, h = (self.frame_h, self.frame_w) if phone_rotation % 2 else (self.frame_w, self.frame_h)
        mapped = map_widget_to_phone(pos.x(), pos.y(), self.width(), self.height(), self.frame_w, self.frame_h, self.rotation, phone_rotation)
        if mapped is None:
            if action != "up" or self._last_touch is None:
                return False
            px, py, w, h = self._last_touch
        else:
            px, py = mapped
        try:
            self.send(f"touch {action} {px} {py} {w} {h} {self.cid}")
            self._last_touch = None if action == "up" else (px, py, w, h)
            return True
        except OSError:
            return False

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus()
            self.dragging = self._send_touch("down", event.position())
            self._drag_origin = (event.position(), time.monotonic()) if self.dragging else None
        elif event.button() == Qt.MouseButton.RightButton:
            try:
                self.send(f"key 4 0 tap {self.cid}")
            except OSError:
                pass

    def mouseMoveEvent(self, event):
        if self.dragging:
            now = time.monotonic()
            if now - self._last_move_ts >= 0.012:
                self._last_move_ts = now
                self._send_touch("move", event.position())

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.dragging:
            self.dragging = False
            start, self._drag_origin = self._drag_origin, None
            if (self._send_touch("up", event.position()) and start and not self.covered and self.cid == 0
                    and self.instance and not self.rect().contains(event.position().toPoint())
                    and (event.position() - start[0]).manhattanLength() >= QApplication.startDragDistance()
                    and 0.15 <= time.monotonic() - start[1] <= 20):
                # Only a boundary release is eligible for a file offer. Neither
                # a local gesture nor a DataBus notice can initiate a transfer.
                try:
                    self.send("drag_out 0")
                except OSError:
                    pass

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta == 0:
            return
        mapped = map_widget_to_phone(
            event.position().x(), event.position().y(),
            self.width(), self.height(), self.frame_w, self.frame_h,
            self.rotation, -self.device_rotation % 4,
        )
        if not mapped:
            return
        px, py = mapped
        w, h = (self.frame_h, self.frame_w) if self.device_rotation % 2 else (self.frame_w, self.frame_h)
        step = int(h * 0.12)
        dy = step if delta > 0 else -step
        y1 = max(20, min(h - 20, py))
        y2 = max(20, min(h - 20, py + dy))
        ym = (y1 + y2) // 2
        try:
            self.send(f"touch down {px} {y1} {w} {h} {self.cid}")
            self.send(f"touch move {px} {ym} {w} {h} {self.cid}")
            self.send(f"touch up {px} {y2} {w} {h} {self.cid}")
        except OSError:
            pass

    def keyPressEvent(self, event):
        code = KEY_MAP.get(event.key())
        if code is not None:
            try:
                self.send(f"key {code} 0 tap {self.cid}")
            except OSError:
                pass
            return
        super().keyPressEvent(event)


def save_frame(paths, image, rotation):
    """Publish a complete, private PNG without replacing an existing screenshot."""
    out = QBuffer()
    out.open(QIODevice.OpenModeFlag.WriteOnly)
    rotated = image.transformed(QTransform().rotate(90 * rotation))
    if not rotated.save(out, "PNG"):
        raise OSError("无法编码截屏")
    folder = paths.current_downloads()
    folder.mkdir(mode=0o700, exist_ok=True, parents=True)
    stem = time.strftime("手机截屏-%Y%m%d-%H%M%S")
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".oppo-shot-") as temp:
        temp.write(out.data())
        temp.flush()
        for i in range(1000):
            path = folder / (stem + (f"-{i}" if i else "") + ".png")
            try:
                os.link(temp.name, path)
            except FileExistsError:
                continue
            return path
    raise OSError("同名文件过多")


class MirrorWindow(QMainWindow):
    statusChanged = Signal(str)

    def __init__(self, paths: NativePaths, cid: int = 0, *, instance=""):
        super().__init__()
        self.paths = paths
        self.cid = cid
        self.setWindowTitle("OPPO 互联 · 手机投屏")
        self.resize(420, 820)
        icon_path = PROJECT_ROOT / "ui/assets/logo.png"
        if icon_path.is_file():
            self.setWindowIcon(QIcon(str(icon_path)))

        self.canvas = MirrorCanvas(paths, cid, self, instance=instance)
        self._state_path = paths.runtime / f"view-state-{instance}.json" if INSTANCE.fullmatch(instance) else None
        state = paths.read_json("oplus-connectd-state.json", {}) if instance else {}
        self._device = state.get("device_id", "") if isinstance(state, dict) else ""
        self._notify_close = True
        self._drop_owner = self._drop_review = None
        self.setAcceptDrops(bool(instance))
        self.canvas.orientationChanged.connect(self._resize_for_rotation)
        self.status_label = QLabel("正在连接投屏流...", self)
        self.status_label.setStyleSheet("color: #666; font-size: 12px;")
        self.statusChanged.connect(self.status_label.setText)

        bar = QWidget(self)
        bar.setStyleSheet("background: #ffffff; border-top: 1px solid #ececec;")
        row = QHBoxLayout(bar)
        row.setContentsMargins(10, 6, 10, 6)
        row.setSpacing(8)
        for label, cmd in [
            ("返回", f"key 4 0 tap {cid}"),
            ("主页", f"key 3 0 tap {cid}"),
            ("多任务", f"key 187 0 tap {cid}"),
            ("结束投屏", f"cast stop {cid}"),
        ]:
            btn = QPushButton(label, bar)
            btn.setStyleSheet(
                "QPushButton { background: #f2f3f5; color: #222; border: none; border-radius: 6px; padding: 5px 10px; font-size: 12px; }"
                "QPushButton:hover { background: #e6e8ec; }"
            )
            btn.clicked.connect(lambda _=False, c=cmd: self._send_cmd(c))
            row.addWidget(btn)
        rotate_button = QPushButton("更多", bar)
        rotate_menu = QMenu(rotate_button)
        rotate_menu.addAction("顺时针旋转 90°", lambda: self.canvas.rotate_picture(1))
        rotate_menu.addAction("逆时针旋转 90°", lambda: self.canvas.rotate_picture(-1))
        rotate_menu.addAction("恢复自动旋转", self.canvas.reset_rotation)
        rotate_menu.addSeparator()
        rotate_menu.addAction("放大窗口", lambda: self._zoom(1.15))
        rotate_menu.addAction("缩小窗口", lambda: self._zoom(1 / 1.15))
        rotate_menu.addAction("全屏观看（F11 进入，Esc 退出）", self._toggle_fullscreen)
        rotate_menu.addAction("保存截屏到接收目录", self._screenshot)
        rotate_menu.addSeparator()
        rotate_menu.addAction("亮屏", lambda: self._send_cmd(f"wake {cid}"))
        if not cid:
            rotate_menu.addAction("熄屏投屏", lambda: self._send_cmd("screen_off"))
        rotate_button.setMenu(rotate_menu)
        row.addWidget(rotate_button)

        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        top = QWidget(self)
        top_row = QHBoxLayout(top)
        top_row.setContentsMargins(12, 6, 12, 6)
        self.status_label.setMinimumWidth(0)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        top_row.addWidget(self.status_label, 1)
        self.stats = QLabel(top)
        self.stats.setStyleSheet("color: #888; font-size: 12px;")
        top_row.addWidget(self.stats)
        layout.addWidget(top)
        layout.addWidget(self.canvas, 1)
        layout.addWidget(bar)
        self.setCentralWidget(container)
        self._bars = top, bar
        self._maximized_before_full = False
        self._full = QShortcut(QKeySequence("F11"), self)
        self._exit_full = QShortcut(QKeySequence("Esc"), self)
        self._exit_full.setEnabled(False)
        for shortcut in (self._full, self._exit_full):
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(self._toggle_fullscreen)
        self.placement = WindowPlacement(self)

        sock_name = "oplus-connectd-video.sock" if cid == 0 else f"oplus-connectd-video-{cid}.sock"
        self._config_stamp = None
        self._shortcuts = {}
        self._stats_time = time.monotonic()
        self._presented = 0
        self._stats_timer = QTimer(self)
        self._stats_timer.timeout.connect(self._tick)
        self._stats_timer.start(1000)
        self.decoder = H264SocketDecoder(
            paths.runtime / sock_name,
            self.canvas.submit_frame,
            self.statusChanged.emit,
        )
        if instance:
            self._watch = QTimer(self)
            self._watch.timeout.connect(self._check_owner)
            self._watch.start(350)
        self._load_options()
        self.canvas._read_rotation()
        self.decoder.start()

    def _drop_point(self, event):
        canvas = self.canvas
        canvas._read_rotation()
        if canvas.covered or canvas.image is None or canvas.image.isNull() or canvas.dragging:
            return
        pos = canvas.mapFrom(self, event.position())
        rot = -canvas.device_rotation % 4
        xy = map_widget_to_phone(pos.x(), pos.y(), canvas.width(), canvas.height(),
                                 canvas.frame_w, canvas.frame_h, canvas.rotation, rot)
        if xy is not None:
            w, h = canvas.frame_w, canvas.frame_h
            return (*xy, *((h, w) if rot % 2 else (w, h)), canvas.device_rotation)

    def dragEnterEvent(self, event):
        self._drop_owner = None
        if (event.mimeData().hasUrls() and not self._drop_review
                and event.possibleActions() & Qt.DropAction.CopyAction):
            self._drop_owner = cast_drop.owner(self.paths, self.cid, self.canvas.instance)
        if self._drop_owner:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.status_label.setText("拖到手机画面上，松开后选择发送方式")
        else:
            event.ignore()
            if event.mimeData().hasUrls():
                self.status_label.setText("当前投屏状态或文件传输服务不可用")

    def dragMoveEvent(self, event):
        if self._drop_owner and self._drop_point(event):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self._drop_owner = None
        self.status_label.setText("正在投屏")
        event.accept()

    def dropEvent(self, event):
        target, self._drop_owner = self._drop_owner, None
        point = self._drop_point(event)
        if (not target or not point or self._drop_review or not event.possibleActions() & Qt.DropAction.CopyAction
                or cast_drop.owner(self.paths, self.cid, self.canvas.instance) != target):
            event.ignore()
            self.status_label.setText("投屏状态已变化，请重新拖入")
            return
        try:
            files = cast_drop.local_files(event.mimeData().urls())
        except (OSError, ValueError, RuntimeError):
            event.ignore()
            self.status_label.setText("请拖入可读取的本地文件或文件夹，不能包含符号链接")
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        dialog = self._drop_review = DropDialog(self, target, files, point)
        dialog.finished.connect(self._submit_drop)
        dialog.open()

    def _submit_drop(self, result):
        dialog, self._drop_review = self._drop_review, None
        if result and dialog.request:
            self.status_label.setText("正在提交文件…")
            cast_drop.send(self, dialog.request, self.status_label.setText)
        else:
            self.status_label.setText("已取消投放")
        dialog.deleteLater()

    def _load_options(self):
        try:
            info = config_file(self.paths, self._device, fallback=True).stat()
            stamp = (info.st_ino, info.st_mtime_ns)
        except OSError:
            stamp = ()
        if stamp == self._config_stamp:
            return
        self._config_stamp = stamp
        prefs = load_preferences(self.paths, self._device)
        self.decoder.set_hardware(prefs["hardware"])
        self.placement.apply(prefs["keepAbove"], prefs["edgeHide"])
        actions = {
            "toggle": self._toggle_all,
            "zoomIn": lambda: self._zoom(1.15),
            "zoomOut": lambda: self._zoom(1 / 1.15),
            "screenshot": self._screenshot,
            "home": lambda: self._send_cmd(f"key 3 0 tap {self.cid}"),
        }
        for name, key in prefs["keys"].items():
            if name not in self._shortcuts:
                shortcut = self._shortcuts[name] = QShortcut(self)
                shortcut.setAutoRepeat(name in ("zoomIn", "zoomOut"))
                shortcut.activated.connect(actions[name])
            self._shortcuts[name].setKey(QKeySequence.fromString(key))

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self.showMaximized() if self._maximized_before_full else self.showNormal()
        else:
            self._maximized_before_full = self.isMaximized()
            self.showFullScreen()
        self.canvas.setFocus()

    def _toggle_all(self):
        if self.canvas.instance:
            try:
                with socket.socket(socket.AF_UNIX) as conn:
                    conn.settimeout(.2)
                    conn.connect(str(self.paths.runtime / "ui.sock"))
                    request = dict(action="toggle-cast", instance=self.canvas.instance)
                    conn.sendall((json.dumps(request) + "\n").encode())
                return
            except OSError:
                pass
        self.showMinimized()

    def _record_visibility(self):
        if getattr(self, "_state_path", None) is not None:
            try:
                save_private_json(self._state_path, self.isVisible() and not self.isMinimized())
            except OSError:
                pass

    def clear_visibility(self):
        path, self._state_path = self._state_path, None
        if path:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def showEvent(self, event):
        super().showEvent(event)
        self._record_visibility()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._record_visibility()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._record_visibility()
            if hasattr(self, "_bars"):
                self._exit_full.setEnabled(self.isFullScreen())
                for bar in self._bars:
                    bar.setVisible(not self.isFullScreen())

    def accept_command(self, conn):
        # Each instance has its own private socket. Never infer a command from
        # a connection (an incomplete write or a probe is not an activation).
        conn.setReadBufferSize(16)
        timer = QTimer(conn)
        timer.setSingleShot(True)
        timer.timeout.connect(conn.abort)
        timer.start(1000)

        def receive():
            if not conn.canReadLine():
                return
            command = bytes(conn.readLine())
            conn.disconnectFromServer()
            if not self._state_path or not owned_window(self.paths, self.cid, self.canvas.instance):
                return
            if command == b"hide\n":
                self.showMinimized()
            elif command == b"show\n":
                self.placement.keep_open()
                self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
                self.show()
                self.raise_()
                self.activateWindow()

        conn.disconnected.connect(conn.deleteLater)
        conn.readyRead.connect(receive)
        receive()

    def _tick(self):
        self._load_options()
        self.placement.check()
        now, shown = time.monotonic(), self.canvas.presented_frames
        fps = round((shown - self._presented) / max(.01, now - self._stats_time))
        self._stats_time, self._presented = now, shown
        if self.canvas.covered or not self.decoder.decoder_name:
            self.stats.clear()
            return
        label = "硬解" if self.decoder.decoder_name in HARDWARE else "软解"
        self.stats.setText(f"{label} · {fps} fps")
        self.stats.setToolTip(self.decoder.decoder_name + " · 实际显示帧率")
        if fps and self.status_label.text().startswith("已连接视频流"):
            self.status_label.setText("正在投屏")

    def _zoom(self, scale):
        if self.isFullScreen() or self.isMaximized():
            if scale > 1:
                return
            self.showNormal()
        available = self.screen().availableGeometry()
        ratio = min(scale, available.width() / self.width(), available.height() / self.height())
        self.resize(round(self.width() * ratio), round(self.height() * ratio))

    def _screenshot(self):
        self.canvas._read_rotation()
        if (self.canvas.covered or self.canvas.image is None or self.canvas.image.isNull()
                or not self.isVisible() or self.isMinimized()
                or self.canvas.instance and not owned_window(self.paths, self.cid, self.canvas.instance)):
            self.status_label.setText("当前画面无法截屏")
            return
        try:
            saved = save_frame(self.paths, self.canvas.image, self.canvas.rotation)
        except OSError:
            self.status_label.setText("无法保存截屏，请检查接收目录")
            return
        self.status_label.setText("已保存到接收目录")
        self.status_label.setToolTip(str(saved))

    def _check_owner(self):
        current = owned_window(self.paths, self.cid, self.canvas.instance)
        if not current or not self.paths.backend_available():
            self._notify_close = False
            self.close()

    def _resize_for_rotation(self, rotation):
        if not self.isMaximized() and not self.isFullScreen():
            self.resize(900, 500) if rotation % 2 else self.resize(420, 820)

    def _send_cmd(self, cmd: str):
        try:
            if cmd.startswith("cast stop"):
                self.close()
            else:
                self.canvas.send(cmd)
        except OSError as error:
            self.status_label.setText(f"发送指令失败：{error}")

    def closeEvent(self, event):
        self.placement.close()
        self.clear_visibility()
        self.decoder.stop()
        try:
            if self._notify_close:
                self.canvas.send(f"cast stop {self.cid}")
                self._notify_close = False
        except OSError:
            pass
        super().closeEvent(event)


def owned_window(paths, cid, instance):
    screen = paths.read_json("oplus-connectd-screen.json", {})
    if not isinstance(screen, dict) or not isinstance(screen.get("windows"), list):
        return None
    return next((w for w in screen["windows"] if isinstance(w, dict) and w.get("cid") == cid
                 and w.get("instance") == instance), None)


def main():
    parser = argparse.ArgumentParser(description="OPPO 互联手机投屏查看窗口")
    parser.add_argument("--cid", type=int, default=0)
    parser.add_argument("--instance", default="")
    parser.add_argument("--smoke-test", action="store_true")
    parser.add_argument("--metrics", type=Path)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()

    paths = NativePaths.default()
    paths.prepare()
    app = QApplication([sys.argv[0]])
    app.setApplicationName("oppo-connect-mirror")
    app.setDesktopFileName("oppo-connect-mirror")
    if args.instance:
        if not INSTANCE.fullmatch(args.instance):
            parser.error("投屏窗口编号无效")
        lock = (paths.runtime / f"viewer-{args.cid}.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        owner = owned_window(paths, args.cid, args.instance)
        if not owner:
            return
    window = MirrorWindow(paths, cid=args.cid, instance=args.instance)
    if args.instance:
        window.setWindowTitle("OPPO 互联 · " + (owner["app"] or ("电竞投屏" if owner["game"] else "手机投屏")))
        server = QLocalServer(window)
        address = str(viewer_socket(paths, args.instance))
        QLocalServer.removeServer(address)
        server.newConnection.connect(lambda: window.accept_command(server.nextPendingConnection()))
        server.listen(address)
        app.aboutToQuit.connect(server.close)
        app.aboutToQuit.connect(window.clear_visibility)
    window.show()
    app.aboutToQuit.connect(window.decoder.stop)
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    signal.signal(signal.SIGINT, lambda *_: app.quit())

    if args.metrics:
        previous = [time.monotonic(), 0, 0]
        def record_metrics():
            now = time.monotonic()
            elapsed = now - previous[0]
            metrics = {
                "decoded_fps": round((window.decoder.decoded_frames - previous[1]) / elapsed, 1),
                "presented_fps": round((window.canvas.presented_frames - previous[2]) / elapsed, 1),
                "frame_size": [window.canvas.frame_w, window.canvas.frame_h],
                "rotation": window.canvas.rotation,
                "decoded_queue_bytes": window.decoder.queue_bytes,
                "decoded_queue_ms": round(window.decoder.queue_ms, 1),
                "presentation_age_ms": round(window.canvas.latest_frame_age_ms, 1),
                "recoveries": window.decoder.recoveries,
                "decoder": window.decoder.decoder_name,
                "fallbacks": window.decoder.fallbacks,
            }
            args.metrics.write_text(json.dumps(metrics, ensure_ascii=False, indent=2))
            if args.screenshot:
                window.grab().save(str(args.screenshot))
            print(json.dumps(metrics), flush=True)
            previous[:] = [now, window.decoder.decoded_frames, window.canvas.presented_frames]
        metrics_timer = QTimer(window)
        metrics_timer.timeout.connect(record_metrics)
        metrics_timer.start(5000)

    if args.smoke_test:
        def finish():
            print(json.dumps({"success": True, "gstreamer": Gst.version_string(), "cid": args.cid}), flush=True)
            window.decoder.stop()
            app.quit()

        QTimer.singleShot(800, finish)

    raise SystemExit(app.exec())


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Lightweight Qt + GStreamer viewer for native O+ Connect phone screen mirroring."""
from __future__ import annotations

from pathlib import Path
import argparse
import fcntl
import json
import signal
import socket
import sys
import threading
import time

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo

from PySide6.QtCore import Qt, QTimer, Signal, QRectF
from PySide6.QtGui import QIcon, QImage, QPainter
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
from native_backend import NativePaths, PROJECT_ROOT, send_control
from cast_controller import INSTANCE, viewer_socket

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
        if pending is not None:
            img, received = pending
            self.latest_frame_age_ms = (time.monotonic() - received) * 1000
            self._on_frame(img)
            self.presented_frames += 1

    def _read_rotation(self):
        try:
            covered = (self.paths.runtime / f"privacy-{self.cid}.flag").read_text() == "1"
        except OSError:
            covered = False
        if covered != self.covered:
            self.covered = covered
            self.dragging = False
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
            self._send_touch("up", event.position())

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


class H264SocketDecoder:
    """Connects to oplus-connectd's Unix H.264 Annex-B socket and decodes frames via GStreamer."""

    def __init__(self, sock_path: Path, on_frame, on_status):
        self.sock_path = sock_path
        self.on_frame = on_frame
        self.on_status = on_status
        self.stop_event = threading.Event()
        self.pipeline = None
        self.thread: threading.Thread | None = None
        self.decoded_frames = 0
        self.recoveries = 0
        self.queue_bytes = 0
        self.queue_ms = 0.0

    def start(self):
        Gst.init(None)
        self.thread = threading.Thread(target=self._run, name="oplus-mirror-rx", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.pipeline is not None:
            self.pipeline.set_state(Gst.State.NULL)

    def _build_pipeline(self):
        desc = (
            "appsrc name=src is-live=true format=time do-timestamp=true block=false ! "
            "h264parse ! avdec_h264 max-threads=4 thread-type=slice ! "
            "queue leaky=downstream max-size-buffers=1 max-size-bytes=0 max-size-time=0 ! "
            "videoconvert ! video/x-raw,format=BGRx ! "
            "appsink name=sink emit-signals=true sync=false drop=true max-buffers=1"
        )
        pipeline = Gst.parse_launch(desc)
        appsrc = pipeline.get_by_name("src")
        appsink = pipeline.get_by_name("sink")

        def on_new_sample(sink):
            sample = sink.emit("pull-sample")
            if sample is None:
                return Gst.FlowReturn.OK
            caps = sample.get_caps()
            video_info = GstVideo.VideoInfo.new_from_caps(caps)
            w, h = video_info.width, video_info.height
            buf = sample.get_buffer()
            ok, map_info = buf.map(Gst.MapFlags.READ)
            if ok:
                try:
                    img = QImage(map_info.data, w, h, video_info.stride[0], QImage.Format.Format_RGB32).copy()
                    self.decoded_frames += 1
                    self.on_frame(img)
                finally:
                    buf.unmap(map_info)
            return Gst.FlowReturn.OK

        appsink.connect("new-sample", on_new_sample)
        pipeline.set_state(Gst.State.PLAYING)
        return pipeline, appsrc

    def _run(self):
        while not self.stop_event.is_set():
            if not self.sock_path.exists():
                self.on_status("正在等待手机投屏视频通道建立...")
                time.sleep(0.4)
                continue
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(1.0)
                sock.connect(str(self.sock_path))
            except OSError:
                time.sleep(0.4)
                continue

            self.on_status("已连接视频流，正在解码画面...")
            pipeline, appsrc = self._build_pipeline()
            self.pipeline = pipeline
            try:
                while not self.stop_event.is_set():
                    try:
                        chunk = sock.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    gst_buf = Gst.Buffer.new_wrapped(chunk)
                    appsrc.emit("push-buffer", gst_buf)
                    self.queue_bytes = appsrc.get_property("current-level-bytes")
                    self.queue_ms = appsrc.get_property("current-level-time") / Gst.MSECOND
                    if self.queue_ms > 750 or self.queue_bytes > 4 * 1024 * 1024:
                        # Reconnect at a fresh keyframe instead of playing an
                        # ever-growing backlog or dropping arbitrary H.264 bytes.
                        self.recoveries += 1
                        self.on_status("正在恢复实时画面...")
                        break
            except OSError:
                pass
            finally:
                sock.close()
                pipeline.set_state(Gst.State.NULL)
                self.pipeline = None
            if not self.stop_event.is_set():
                self.on_status("视频流已断开，正在重新等待...")
                time.sleep(0.5)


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
        self._notify_close = True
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
            ("亮屏", f"wake {cid}"),
            ("熄屏投屏", "screen_off"),
            ("结束投屏", f"cast stop {cid}"),
        ]:
            if cid and cmd == "screen_off":
                continue
            btn = QPushButton(label, bar)
            btn.setStyleSheet(
                "QPushButton { background: #f2f3f5; color: #222; border: none; border-radius: 6px; padding: 5px 10px; font-size: 12px; }"
                "QPushButton:hover { background: #e6e8ec; }"
            )
            btn.clicked.connect(lambda _=False, c=cmd: self._send_cmd(c))
            row.addWidget(btn)
        rotate_button = QPushButton("旋转", bar)
        rotate_menu = QMenu(rotate_button)
        rotate_menu.addAction("顺时针旋转 90°", lambda: self.canvas.rotate_picture(1))
        rotate_menu.addAction("逆时针旋转 90°", lambda: self.canvas.rotate_picture(-1))
        rotate_menu.addAction("恢复自动旋转", self.canvas.reset_rotation)
        rotate_button.setMenu(rotate_menu)
        row.addWidget(rotate_button)

        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        top = QWidget(self)
        top_row = QHBoxLayout(top)
        top_row.setContentsMargins(12, 6, 12, 6)
        top_row.addWidget(self.status_label)
        layout.addWidget(top)
        layout.addWidget(self.canvas, 1)
        layout.addWidget(bar)
        self.setCentralWidget(container)

        sock_name = "oplus-connectd-video.sock" if cid == 0 else f"oplus-connectd-video-{cid}.sock"
        self.decoder = H264SocketDecoder(
            paths.runtime / sock_name,
            self.canvas.submit_frame,
            self.statusChanged.emit,
        )
        if instance:
            self._watch = QTimer(self)
            self._watch.timeout.connect(self._check_owner)
            self._watch.start(350)
        self.decoder.start()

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
    return next((w for w in screen.get("windows", []) if w.get("cid") == cid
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
        def activate():
            conn = server.nextPendingConnection()
            conn.disconnectFromServer()
            conn.deleteLater()
            if window.isMinimized():
                window.showNormal()
            window.raise_()
            window.activateWindow()
        server.newConnection.connect(activate)
        server.listen(address)
        app.aboutToQuit.connect(server.close)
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

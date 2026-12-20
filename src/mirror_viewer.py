#!/usr/bin/env python3
"""Lightweight Qt + GStreamer viewer for native O+ Connect phone screen mirroring."""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import signal
import socket
import sys
import threading
import time

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QImage, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_backend import NativePaths, PROJECT_ROOT, send_control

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


def map_widget_to_phone(x: float, y: float, widget_w: int, widget_h: int, frame_w: int, frame_h: int) -> tuple[int, int] | None:
    """Map pointer coordinates inside a letterboxed video widget onto phone pixel coordinates."""
    if widget_w <= 0 or widget_h <= 0 or frame_w <= 0 or frame_h <= 0:
        return None
    scale = min(widget_w / frame_w, widget_h / frame_h)
    draw_w = frame_w * scale
    draw_h = frame_h * scale
    off_x = (widget_w - draw_w) / 2.0
    off_y = (widget_h - draw_h) / 2.0
    if x < off_x or x > off_x + draw_w or y < off_y or y > off_y + draw_h:
        return None
    px = int(round((x - off_x) / scale))
    py = int(round((y - off_y) / scale))
    return max(0, min(frame_w - 1, px)), max(0, min(frame_h - 1, py))


class MirrorCanvas(QWidget):
    frameReady = Signal(QImage)

    def __init__(self, paths: NativePaths, cid: int = 0, parent=None):
        super().__init__(parent)
        self.paths = paths
        self.cid = cid
        self.image: QImage | None = None
        self.frame_w = 1220
        self.frame_h = 2712
        self.dragging = False
        self._last_move_ts = 0.0
        self.setMinimumSize(360, 680)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.frameReady.connect(self._on_frame)

    def _on_frame(self, img: QImage):
        self.image = img
        self.frame_w = img.width()
        self.frame_h = img.height()
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if not self.image or self.image.isNull():
            painter.setPen(Qt.GlobalColor.lightGray)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "等待手机投屏视频流...\n请在手机端确认允许投屏")
            return
        scaled = self.image.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        x = (self.width() - scaled.width()) // 2
        y = (self.height() - scaled.height()) // 2
        painter.drawImage(x, y, scaled)

    def _send_touch(self, action: str, pos):
        mapped = map_widget_to_phone(pos.x(), pos.y(), self.width(), self.height(), self.frame_w, self.frame_h)
        if not mapped:
            return
        px, py = mapped
        try:
            send_control(self.paths, f"touch {action} {px} {py} {self.frame_w} {self.frame_h} {self.cid}")
        except OSError:
            pass

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.dragging = True
            self.setFocus()
            self._send_touch("down", event.position())
        elif event.button() == Qt.MouseButton.RightButton:
            try:
                send_control(self.paths, f"key 4 0 tap {self.cid}")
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
        )
        if not mapped:
            return
        px, py = mapped
        step = int(self.frame_h * 0.12)
        dy = step if delta > 0 else -step
        y1 = max(20, min(self.frame_h - 20, py))
        y2 = max(20, min(self.frame_h - 20, py + dy))
        ym = (y1 + y2) // 2
        try:
            send_control(self.paths, f"touch down {px} {y1} {self.frame_w} {self.frame_h} {self.cid}")
            send_control(self.paths, f"touch move {px} {ym} {self.frame_w} {self.frame_h} {self.cid}")
            send_control(self.paths, f"touch up {px} {y2} {self.frame_w} {self.frame_h} {self.cid}")
        except OSError:
            pass

    def keyPressEvent(self, event):
        code = KEY_MAP.get(event.key())
        if code is not None:
            try:
                send_control(self.paths, f"key {code} 0 tap {self.cid}")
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
            "appsrc name=src is-live=true format=time block=false ! "
            "h264parse ! avdec_h264 ! videoconvert ! "
            "video/x-raw,format=RGB ! appsink name=sink emit-signals=true sync=false drop=true max-buffers=2"
        )
        pipeline = Gst.parse_launch(desc)
        appsrc = pipeline.get_by_name("src")
        appsink = pipeline.get_by_name("sink")

        def on_new_sample(sink):
            sample = sink.emit("pull-sample")
            if sample is None:
                return Gst.FlowReturn.OK
            caps = sample.get_caps()
            struct = caps.get_structure(0)
            w = struct.get_value("width")
            h = struct.get_value("height")
            buf = sample.get_buffer()
            ok, map_info = buf.map(Gst.MapFlags.READ)
            if ok:
                try:
                    raw = bytes(map_info.data)
                    img = QImage(raw, w, h, w * 3, QImage.Format.Format_RGB888).copy()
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

    def __init__(self, paths: NativePaths, cid: int = 0):
        super().__init__()
        self.paths = paths
        self.cid = cid
        self.setWindowTitle("OPPO 互联 · 手机投屏")
        self.resize(420, 820)
        icon_path = PROJECT_ROOT / "dist/native-assets/logo.png"
        if icon_path.is_file():
            self.setWindowIcon(QIcon(str(icon_path)))

        self.canvas = MirrorCanvas(paths, cid, self)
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
            btn = QPushButton(label, bar)
            btn.setStyleSheet(
                "QPushButton { background: #f2f3f5; color: #222; border: none; border-radius: 6px; padding: 5px 10px; font-size: 12px; }"
                "QPushButton:hover { background: #e6e8ec; }"
            )
            btn.clicked.connect(lambda _=False, c=cmd: self._send_cmd(c))
            row.addWidget(btn)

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
            self.canvas.frameReady.emit,
            self.statusChanged.emit,
        )
        self.decoder.start()

    def _send_cmd(self, cmd: str):
        try:
            send_control(self.paths, cmd)
            if cmd.startswith("cast stop"):
                self.close()
        except OSError as error:
            self.status_label.setText(f"发送指令失败：{error}")

    def closeEvent(self, event):
        self.decoder.stop()
        try:
            send_control(self.paths, f"cast stop {self.cid}")
        except OSError:
            pass
        super().closeEvent(event)


def main():
    parser = argparse.ArgumentParser(description="OPPO 互联手机投屏查看窗口")
    parser.add_argument("--cid", type=int, default=0)
    parser.add_argument("--smoke-test", action="store_true")
    args = parser.parse_args()

    paths = NativePaths.default()
    paths.prepare()
    app = QApplication([sys.argv[0]])
    app.setApplicationName("oppo-connect-mirror")
    window = MirrorWindow(paths, cid=args.cid)
    window.show()
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    signal.signal(signal.SIGINT, lambda *_: app.quit())

    if args.smoke_test:
        def finish():
            print(json.dumps({"success": True, "gstreamer": Gst.version_string(), "cid": args.cid}), flush=True)
            window.decoder.stop()
            app.quit()

        QTimer.singleShot(800, finish)

    raise SystemExit(app.exec())


if __name__ == "__main__":
    main()

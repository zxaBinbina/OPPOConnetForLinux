"""Receive Annex-B H.264 from the selected cast window over its private Unix socket."""
import socket
import threading
import time
from pathlib import Path

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstVideo
from PySide6.QtGui import QImage

HARDWARE = ("vah264dec", "nvh264dec", "qsvh264dec", "v4l2slh264dec", "v4l2h264dec", "vaapih264dec")
SOFTWARE = ("avdec_h264", "openh264dec")


def decoder_names(hardware):
    return [name for name in ((HARDWARE if hardware else ()) + SOFTWARE) if Gst.ElementFactory.find(name)]


class H264SocketDecoder:
    """Prefer a local hardware decoder and request a fresh keyframe on fallback."""

    def __init__(self, sock_path: Path, on_frame, on_status, *, hardware=True):
        self.sock_path = sock_path
        self.on_frame = on_frame
        self.on_status = on_status
        self.stop_event = threading.Event()
        self._reset = threading.Event()
        self._hardware = hardware
        self.decoder_name = ""
        self.pipeline = None
        self.thread: threading.Thread | None = None
        self.decoded_frames = 0
        self.recoveries = 0
        self.fallbacks = 0
        self.queue_bytes = 0
        self.queue_ms = 0.0

    def start(self):
        Gst.init(None)
        self.thread = threading.Thread(target=self._run, name="oplus-mirror-rx", daemon=True)
        self.thread.start()

    def set_hardware(self, enabled):
        if self._hardware != enabled:
            self._hardware = enabled
            self._reset.set()

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(1)

    def _new_sample(self, sink):
        sample = sink.emit("pull-sample")
        if sample is None or self.stop_event.is_set() or self._reset.is_set():
            return Gst.FlowReturn.OK
        info = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
        buf = sample.get_buffer()
        ok, mapped = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.ERROR
        try:
            img = QImage(mapped.data, info.width, info.height, info.stride[0], QImage.Format.Format_RGB32).copy()
            if img.isNull():
                return Gst.FlowReturn.ERROR
            self.decoded_frames += 1
            self.on_frame(img)
        finally:
            buf.unmap(mapped)
        return Gst.FlowReturn.OK

    def _build_pipeline(self, name):
        decoder = name + (" max-threads=4 thread-type=slice" if name == "avdec_h264" else "")
        pipeline = Gst.parse_launch(
            "appsrc name=src is-live=true format=time do-timestamp=true block=false ! "
            f"h264parse ! {decoder} ! "
            "queue leaky=downstream max-size-buffers=1 max-size-bytes=0 max-size-time=0 ! "
            "videoconvert ! video/x-raw,format=BGRx ! "
            "appsink name=sink emit-signals=true sync=false drop=true max-buffers=1"
        )
        pipeline.get_by_name("sink").connect("new-sample", self._new_sample)
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            pipeline.set_state(Gst.State.NULL)
            raise RuntimeError("decoder start failed")
        return pipeline

    def _receive(self, sock, pipeline, name):
        bus = pipeline.get_bus()
        source = pipeline.get_by_name("src")
        self.queue_bytes = self.queue_ms = 0
        before = self.decoded_frames
        first_byte = None
        while not self.stop_event.is_set() and not self._reset.is_set():
            if bus.pop_filtered(Gst.MessageType.ERROR):
                raise RuntimeError("GStreamer decode error")
            if (first_byte and self.decoded_frames == before and time.monotonic() - first_byte > 3
                    and name in HARDWARE):
                # An installed driver can accept PLAYING and still fail to deliver
                # a single frame. Waiting for the phone's permission has no timer.
                raise RuntimeError("no first frame")
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                return
            if first_byte is None:
                first_byte = time.monotonic()
            if source.emit("push-buffer", Gst.Buffer.new_wrapped(chunk)) != Gst.FlowReturn.OK:
                raise RuntimeError("GStreamer rejected buffer")
            self.queue_bytes = source.get_property("current-level-bytes")
            self.queue_ms = source.get_property("current-level-time") / Gst.MSECOND
            if self.queue_ms > 750 or self.queue_bytes > 4 * 1024 * 1024:
                # Do not drop arbitrary compressed bytes. A reconnect asks the
                # sender for another IDR, preserving low latency and sync.
                self.recoveries += 1
                if self.decoded_frames == before and name in HARDWARE:
                    raise RuntimeError("decoder stalled at startup")
                self.on_status("正在恢复实时画面…")
                return

    def _run(self):
        self._reset.set()
        while not self.stop_event.is_set():
            if self._reset.is_set():
                self._reset.clear()
                names = decoder_names(self._hardware)
                if not names:
                    self.on_status("未找到 H.264 解码器，请安装 GStreamer libav 插件")
                    self.stop_event.wait(2)
                    self._reset.set()
                    continue
            if not self.sock_path.exists():
                self.on_status("正在等待手机投屏视频通道建立…")
                self.stop_event.wait(.4)
                continue
            name = names[0]
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(.3)
                    sock.connect(str(self.sock_path))
                    self.on_status("已连接视频流，正在解码画面…")
                    self.pipeline = self._build_pipeline(name)
                    self.decoder_name = name
                    self._receive(sock, self.pipeline, name)
            except OSError:
                pass
            except (GLib.Error, RuntimeError):
                if len(names) > 1:
                    names.pop(0)
                    self.fallbacks += 1
                    self.on_status(f"{name} 不可用，正在尝试 {names[0]}…")
                else:
                    self.on_status("视频解码失败，正在重试…")
                    self.stop_event.wait(1)
            finally:
                if self.pipeline is not None:
                    self.pipeline.set_state(Gst.State.NULL)
                    self.pipeline = None
                self.decoder_name = ""
            if not self._reset.is_set():
                self.stop_event.wait(.25)

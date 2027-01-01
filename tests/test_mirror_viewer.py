from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from mirror_viewer import Gst, H264SocketDecoder, MirrorCanvas
from native_backend import NativePaths


class MirrorPlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["mirror-tests", "-platform", "offscreen"])
        Gst.init(None)

    def test_slow_display_keeps_only_the_latest_frame_and_rotates_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = NativePaths(root, root, root, root / "binary", root / "log")
            canvas = MirrorCanvas(paths)
            for color in (0xFF112233, 0xFF445566, 0xFF778899):
                image = QImage(100, 200, QImage.Format.Format_RGB32)
                image.fill(color)
                canvas.submit_frame(image)
            canvas._present_latest()
            self.assertEqual(canvas.presented_frames, 1)
            self.assertEqual(canvas.image.pixel(0, 0), 0xFF778899)
            self.assertIsNone(canvas._pending_frame)
            (root / "oplus-connectd-rotation-0.flag").write_text("1")
            canvas._read_rotation()
            self.assertEqual(canvas.rotation, 3)
            canvas.rotate_picture(1)
            self.assertEqual(canvas.rotation, 0)
            canvas.reset_rotation()
            self.assertEqual(canvas.rotation, 3)
            canvas.deleteLater()

    def test_privacy_cover_discards_old_frames_and_input_until_phone_lifts_it(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = NativePaths(root, root, root, root / "binary", root / "log")
        canvas = MirrorCanvas(paths, 2, instance="0123456789abcdef")
        image = QImage(100, 100, QImage.Format.Format_RGB32)
        image.fill(0xff112233)
        canvas.submit_frame(image)
        canvas._present_latest()
        self.assertIsNotNone(canvas.image)
        with patch("mirror_viewer.send_control") as send:
            (root / "privacy-2.flag").write_text("1")
            canvas._read_rotation()
            canvas.submit_frame(image)
            canvas._present_latest()
            self.assertIsNone(canvas.image)
            canvas.send("key 3 0 tap 2")
            send.assert_not_called()
            (root / "privacy-2.flag").write_text("0")
            canvas._read_rotation()
            self.assertIsNone(canvas.image)
            canvas.send("key 3 0 tap 2")
            send.assert_called_once_with(paths, "window 0123456789abcdef key 3 0 tap 2")
        canvas.deleteLater()

    def test_realtime_h264_with_slow_consumer_drops_decoded_frames_without_backlog(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "video.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(path))
            listener.listen()
            encoder = Gst.parse_launch(
                "videotestsrc is-live=true pattern=ball ! "
                "video/x-raw,width=320,height=240,framerate=60/1 ! "
                "x264enc tune=zerolatency speed-preset=ultrafast byte-stream=true key-int-max=15 ! "
                "video/x-h264,stream-format=byte-stream,alignment=au ! "
                "appsink name=encoded sync=false"
            )
            encoded = encoder.get_by_name("encoded")
            stop = threading.Event()
            def write_stream():
                with listener.accept()[0] as connection:
                    while not stop.is_set():
                        sample = encoded.emit("try-pull-sample", Gst.SECOND)
                        if sample is None:
                            continue
                        buffer = sample.get_buffer()
                        try:
                            connection.sendall(buffer.extract_dup(0, buffer.get_size()))
                        except OSError:
                            break
            writer = threading.Thread(target=write_stream, daemon=True)
            frames = []
            def slow_consumer(image):
                frames.append((image.width(), image.height()))
                time.sleep(.04)
            decoder = H264SocketDecoder(path, slow_consumer, lambda _: None)
            try:
                encoder.set_state(Gst.State.PLAYING)
                writer.start()
                decoder.start()
                deadline = time.monotonic() + 3
                while len(frames) < 20 and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertGreaterEqual(len(frames), 20)
                self.assertEqual(set(frames), {(320, 240)})
                self.assertLess(decoder.queue_bytes, 1024 * 1024)
                self.assertEqual(decoder.recoveries, 0)
            finally:
                stop.set()
                decoder.stop()
                encoder.set_state(Gst.State.NULL)
                listener.close()
                if decoder.thread:
                    decoder.thread.join(2)
                writer.join(2)


if __name__ == "__main__":
    unittest.main()

from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtGui import QImage
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from mirror_viewer import Gst, H264SocketDecoder, MirrorCanvas, MirrorWindow
from cast_decoder import decoder_names, SOFTWARE
from cast_preferences import CONFIG, DEFAULT_KEYS
from native_backend import NativePaths, save_private_json


class MirrorPlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["mirror-tests", "-platform", "offscreen"])
        Gst.init(None)

    def test_only_a_held_left_release_outside_a_live_primary_viewer_flags_drag_out(self):
        from PySide6.QtCore import QPoint
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = NativePaths(root, root, root, root / "binary", root / "log")
        canvas = MirrorCanvas(paths, instance="e"*16)
        self.addCleanup(canvas.close)
        canvas.resize(320, 480)
        canvas.show()
        canvas.image = QImage(320, 480, QImage.Format.Format_RGB32)
        canvas.frame_w, canvas.frame_h = 320, 480
        for cid, hold, end, outside in ((0, 1, QPoint(310,20), False), (0, 0, QPoint(353,50), False),
                                        (1, 1, QPoint(360,20), False), (0, 1, QPoint(-23,120), True)):
            canvas.cid = cid
            with patch("mirror_viewer.send_control") as send:
                QTest.mousePress(canvas, Qt.LeftButton, pos=QPoint(90, 120))
                position, started = canvas._drag_origin
                canvas._drag_origin = (position, started - hold)
                QTest.mouseRelease(canvas, Qt.LeftButton, pos=end)
                events = [call.args[1].split()[2] for call in send.call_args_list]
                self.assertEqual(events, ["touch","touch"] + (["drag_out"] if outside else []))
                self.assertIsNone(canvas._drag_origin)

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

    def test_viewer_shortcuts_apply_live_and_capture_only_uncovered_rotated_pixels(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = NativePaths(root, root, root / "dl", root / "binary", root / "log")
        with patch("mirror_viewer.send_control") as send, patch.object(H264SocketDecoder, "start"):
            window = MirrorWindow(paths)
            try:
                window.show()
                window.activateWindow()
                window.canvas.setFocus()
                QTest.qWait(40)
                image = QImage(50, 120, QImage.Format.Format_RGB32)
                image.fill(0xff112233)
                image.setPixel(0, 0, 0xff445566)
                window.canvas._on_frame(image)
                window.canvas.rotate_picture(1)
                QTest.keyClick(window.canvas, Qt.Key_H, Qt.AltModifier)
                send.assert_called_once_with(paths, "key 3 0 tap 0")
                save_private_json(root / CONFIG, dict(hardware=False, keys=DEFAULT_KEYS | {"screenshot": "Alt+T"}))
                window._tick()
                self.assertFalse(window.decoder._hardware)
                QTest.keyClick(window.canvas, Qt.Key_A, Qt.AltModifier)
                self.assertFalse(paths.downloads.exists())
                for _ in range(2):
                    QTest.keyClick(window.canvas, Qt.Key_T, Qt.AltModifier)
                shots = list(paths.downloads.glob("*.png"))
                self.assertEqual(len(shots), 2)
                saved = QImage(str(shots[0]))
                self.assertEqual((saved.width(), saved.height()), (120, 50))
                self.assertEqual(saved.pixel(119, 0), 0xff445566)
                self.assertEqual(shots[0].stat().st_mode & 0o777, 0o600)
                (root / "privacy-0.flag").write_text("1")
                QTest.keyClick(window.canvas, Qt.Key_T, Qt.AltModifier)
                self.assertIn("无法截屏", window.status_label.text())
                self.assertEqual(len(list(paths.downloads.glob("*"))), 2)
            finally:
                window.close()
                window.deleteLater()

    def test_software_only_skips_accelerators(self):
        self.assertTrue(decoder_names(False))
        self.assertTrue(set(decoder_names(False)) <= set(SOFTWARE))

    def test_bad_hardware_element_falls_back_to_software_and_decodes(self):
        with patch("cast_decoder.decoder_names", return_value=["missingtestdecoder", "avdec_h264"]):
            self._stream(failures=1)

    def test_realtime_h264_with_slow_consumer_drops_decoded_frames_without_backlog(self):
        self._stream()

    def _stream(self, failures=0):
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
                for _ in range(failures):
                    with listener.accept()[0] as connection:
                        connection.settimeout(2)
                        connection.recv(10)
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
            decoder = H264SocketDecoder(path, slow_consumer, lambda _: None, hardware=bool(failures))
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
                self.assertEqual(decoder.fallbacks, failures)
                self.assertIn(decoder.decoder_name, SOFTWARE)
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

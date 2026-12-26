from pathlib import Path
import json
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths
from native_controller import NativeController


class StartupReconnectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="oppo-controller-")
        root = Path(self.temporary.name)
        self.paths = NativePaths(root / "config", root / "run", root / "downloads", root / "binary", root / "log")
        self.paths.prepare()
        with patch("native_controller.detect_interfaces", return_value=[]):
            self.controller = NativeController(self.paths)
        self.controller.data.update(running=True, hasPaired=True, connected=False, autoConnect=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.paths.runtime / "oplus-connectd.sock"))
        self.listener.listen()
        self.listener.settimeout(.05)

    def tearDown(self):
        self.controller.shutdown()
        self.controller.deleteLater()
        self.listener.close()
        self.temporary.cleanup()

    def test_one_startup_attempt_through_real_control_socket(self):
        self.controller.maybe_reconnect()
        self.controller.maybe_reconnect()
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"senseless\n")
        with self.assertRaises(TimeoutError):
            self.listener.accept()

    def test_preview_disabled_and_connected_sessions_do_not_dial(self):
        for state in [dict(autoConnect=False), dict(connected=True), dict(hasPaired=False), dict(running=False)]:
            with self.subTest(state=state):
                original = self.controller.data.copy()
                self.controller.data.update(state)
                self.controller.maybe_reconnect()
                with self.assertRaises(TimeoutError):
                    self.listener.accept()
                self.controller.data = original
        self.controller.attach = True
        self.controller.maybe_reconnect()
        with self.assertRaises(TimeoutError):
            self.listener.accept()

    def test_clipboard_settings_preserve_disabled_auto_connect(self):
        self.controller.setAutoConnect(False)
        self.paths.save_preferences(clipboard=False, notifications=True)
        preferences = json.loads((self.paths.config / "config.json").read_text())
        self.assertFalse(preferences["Automaticdeviceconnection"])

    def test_edit_watch_detects_local_modification_and_sends_put_edit(self):
        self.controller.data.update(connected=True, fileReady=True)
        self.paths.downloads.mkdir(parents=True, exist_ok=True)
        local_file = self.paths.downloads / "测试笔记.txt"
        local_file.write_text("初始内容 v1\n", encoding="utf-8")
        remote_path = "/storage/emulated/0/Documents/测试笔记.txt"
        self.assertTrue(self.controller.watch_local_edit(local_file, remote_path))
        self.assertEqual(self.controller.watchedEditCount, 1)

        # 未修改时不应触发回写
        self.controller.check_edit_watches()
        with self.assertRaises(TimeoutError):
            self.listener.accept()

        # 修改内容并推进时间戳后，应自动通过控制套接字发送 put_edit
        local_file.write_text("修改后的内容 v2\n", encoding="utf-8")
        self.controller.check_edit_watches()
        with self.listener.accept()[0] as connection:
            payload = connection.recv(2048).decode("utf-8")
        self.assertTrue(payload.startswith("put_edit "))
        self.assertIn("测试笔记.txt", payload)
        self.assertIn(remote_path, payload)

    def test_set_preferences_pushes_ability_when_connected(self):
        self.controller.data.update(connected=True)
        self.controller.setPreferences(True, False, True)
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"push_ability\n")

    def test_screen_expand_and_audio_quality_send_control_commands(self):
        self.controller.data.update(connected=True)
        self.controller.startExpand(1)
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"expand start 1\n")
        self.controller.stopExpand()
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"expand stop\n")
        self.controller.setAudioMode("both")
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"audio both\n")
        self.controller.setQualityMode("hd")
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"quality hd\n")
        self.controller.setQualityMode("uhd")
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"quality uhd\n")
        self.controller.setFrameRate(144)
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"fps 144\n")
        self.controller.setFrameRate(0)
        self.assertEqual(self.controller.frameRate, 144)
        with self.assertRaises(TimeoutError):
            self.listener.accept()


class MirrorCoordinateTests(unittest.TestCase):
    def test_rotated_touch_coordinates_follow_the_displayed_picture(self):
        from mirror_viewer import map_widget_to_phone
        for rotation, display in [(0, (100, 200)), (1, (200, 100)), (2, (100, 200)), (3, (200, 100))]:
            with self.subTest(rotation=rotation):
                w, h = display
                self.assertEqual(map_widget_to_phone(w / 2, h / 2, w, h, 100, 200, rotation), (w // 2, h // 2))
        self.assertEqual(map_widget_to_phone(0, 0, 200, 100, 100, 200, 1), (0, 0))
        self.assertEqual(map_widget_to_phone(0, 0, 200, 100, 100, 200, 3), (0, 0))
        self.assertEqual(map_widget_to_phone(0, 0, 100, 200, 100, 200, 0, 3), (0, 99))
        self.assertIsNone(map_widget_to_phone(0, 0, 300, 100, 100, 200, 1))

    def test_map_widget_to_phone_handles_letterboxing(self):
        from mirror_viewer import map_widget_to_phone
        # 100x200 frame inside 200x200 widget -> draw rect x in [50, 150], y in [0, 200]
        self.assertIsNone(map_widget_to_phone(10, 100, 200, 200, 100, 200))
        self.assertEqual(map_widget_to_phone(100, 100, 200, 200, 100, 200), (50, 100))
        self.assertEqual(map_widget_to_phone(50, 0, 200, 200, 100, 200), (0, 0))

    def test_remote_control_status_detector_reports_krdp_and_address(self):
        from native_backend import LanInterface
        from remote_control import detect_remote_control_status
        info = detect_remote_control_status(
            "192.168.3.137",
            unit_checker=lambda _unit: True,
            port_checker=lambda _host, _port: True,
        )
        self.assertEqual(info["rdp_address"], "192.168.3.137:3389")
        self.assertTrue(info["rdp_port_open"])
        iface = LanInterface(name="wlp3s0", address="192.168.3.137", prefix=24, kind="wifi", ssid="Home")
        with tempfile.TemporaryDirectory(prefix="oppo-iface-") as tmp:
            root = Path(tmp)
            paths = NativePaths(root / "config", root / "run", root / "downloads", root / "binary", root / "log")
            paths.prepare()
            with patch("native_controller.detect_interfaces", return_value=[iface]):
                ctrl = NativeController(paths)
            try:
                self.assertEqual(ctrl.rdpAddress, "192.168.3.137:3389")
            finally:
                ctrl.shutdown()
                ctrl.deleteLater()


if __name__ == "__main__":
    unittest.main()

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
            self.assertEqual(connection.recv(1024), b"connect\n")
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


if __name__ == "__main__":
    unittest.main()

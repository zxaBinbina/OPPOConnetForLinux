"""Exercise local HTTP catalog, private viewer control and per-phone routing."""
import base64
import http.server
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from cast_controller import endpoint, fetch_apps, viewer_socket
from cast_preferences import CONFIG, DEFAULT_KEYS, config_file, load_preferences
from native_backend import NativePaths, save_private_json
from native_controller import NativeController


class CatalogTest(unittest.TestCase):
    def test_parser_uses_only_the_catalog_path_and_filters_entries(self):
        requests = []
        catalog = {"org.example.reader": dict(name="fallback", name64=base64.b64encode("阅读".encode()).decode(),
                                               icon="file:///tmp/example.png"),
                   "a.b": dict(name="示例\u202e", name64="bad!"),
                   "../../invalid": {}, "app;test": {}, "app.name\n": {}, "org.blank": None}
        class Server(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200 if len(requests) == 1 else 302)
                self.send_header("Content-Type", "application/json")
                self.send_header("Location", "http://invalid.example.invalid")
                self.end_headers()
                if len(requests) == 1:
                    body = json.dumps({"all_white_app": catalog})
                    self.wfile.write(json.dumps(dict(code=200, data=body)).encode())

            def log_message(self, *args):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), Server) as server:
            thread = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
            thread.start()
            try:
                rows = fetch_apps(*server.server_address)
                self.assertEqual(set(rows), {"org.example.reader", "a.b"})
                self.assertEqual(rows["org.example.reader"]["name"], "阅读")
                self.assertFalse(rows["org.example.reader"]["icon"])
                self.assertEqual(rows["a.b"]["name"], "示例")
                with self.assertRaises(ValueError):
                    fetch_apps(*server.server_address)
                self.assertEqual(requests, ["/data/all_white_app"] * 2)
            finally:
                server.shutdown()
                thread.join(1)

    def test_requires_connected_transport_and_numeric_address(self):
        state = dict(connected=True, device_id="aa", peer="192.0.2.1", transport="lan", cast_app_port=12345)
        self.assertEqual(endpoint(state), ("192.0.2.1", 12345))
        for invalid in (dict(connected=False), dict(peer="http://example.org"), dict(cast_app_port=0),
                        dict(peer="127.0.0.1"), dict(peer="224.0.0.1"), dict(cast_app_port=65536)):
            self.assertIsNone(endpoint(state | invalid))
        self.assertEqual(endpoint(state | dict(peer="127.0.0.1", transport="usb")), ("127.0.0.1", 12345))


class CastWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["cast-tests", "-platform", "offscreen"])

    def test_settings_are_durable_and_reject_duplicate_or_reserved_keys(self):
        options = self.cast.options
        options.setHardware(False)
        self.ui.setFrameRate(144)
        self.ui.setAudioMode("phone")
        self.ui.setQualityMode("uhd")
        self.assertTrue(options.setKey("home", Qt.Key_W, Qt.AltModifier.value))
        self.assertTrue(options.setKey("home", Qt.Key_F4, Qt.AltModifier.value))
        self.assertTrue(options.setKey("home", Qt.Key_L, Qt.ControlModifier.value))
        self.assertFalse(options.setKey("home", Qt.Key_R, Qt.AltModifier.value))
        self.assertEqual(load_preferences(self.paths, "AA"), dict(hardware=False, frameRate=144, qualityMode="uhd",
                         keepAbove=False, edgeHide=False,
                         audioMode="phone", keys=DEFAULT_KEYS | {"home": "Alt+R"}))
        self.assertEqual(config_file(self.paths, "aa").stat().st_mode & 0o777, 0o600)
        save_private_json(self.paths.config / CONFIG, dict(hardware="1", frameRate=480, audioMode=["pc"],
                          keys=DEFAULT_KEYS | {"home": "Alt+W"}))
        self.assertEqual(load_preferences(self.paths), dict(hardware=True, frameRate=60, qualityMode="standard",
                         keepAbove=False, edgeHide=False,
                         audioMode="pc", keys=DEFAULT_KEYS))

    def test_switching_phones_keeps_independent_defaults_and_window_options(self):
        save_private_json(self.paths.config / CONFIG, dict(hardware=False, frameRate=96, edgeHide="yes"))
        opts = self.cast.options
        opts.setEdgeHide(True)
        opts.setKeepAbove(True)
        self.ui.setFrameRate(120)
        self.state.update(device_id="bb", selection=2)
        self.update({})
        self.assertFalse(opts.edgeHide or opts.keepAbove or opts.hardware)
        self.assertEqual(self.ui.frameRate, 96)
        self.ui.setAudioMode("phone")
        self.state.update(device_id="AA", selection=3)
        self.update({})
        self.assertTrue(opts.edgeHide and opts.keepAbove and opts.hardware)
        self.assertEqual((self.ui.frameRate, self.ui.audioMode), (120, "pc"))
        self.assertEqual(load_preferences(self.paths, "bb")["audioMode"], "phone")
        self.assertEqual(config_file(self.paths, "../../x").parent, self.paths.config)

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = NativePaths(*(root / k for k in ("config", "run", "dl", "bin", "log")))
        self.paths.prepare()
        with patch("native_controller.detect_interfaces", return_value=[]):
            self.ui = NativeController(self.paths, attach=True)
        self.addCleanup(self.ui.shutdown)
        self.ui.timer.stop()
        self.command = self.enterContext(patch.object(self.ui, "command", return_value=True))
        self.viewer = self.enterContext(patch("cast_controller.subprocess.Popen"))
        self.ui.data.update(connected=True, multiDevice=True)
        self.ui._active_device = "aa"
        self.ui._selection = 1
        self.cast = self.ui.cast
        self.state = dict(connected=True, device_id="aa", selection=1, cast_app_port=12345, transport="lan",
                          peer="192.0.2.1", recent_apps=["org.test.reader", "org.test.notes", "bad entry"])
        self.update({})

    def update(self, screen):
        save_private_json(self.paths.runtime / "oplus-connectd-state.json", self.state)
        self.cast.sync(self.state, screen)

    def test_unlock_preference_requires_a_current_authenticated_phone_and_confirmation(self):
        self.assertFalse(self.cast.unlockAvailable)
        self.cast.setAutoUnlock(True)
        self.command.assert_not_called()
        self.state["cast_unlock"] = "every"
        self.update({})
        self.cast.setAutoUnlock(True)
        self.assertTrue(self.cast.unlockPending)
        self.assertFalse(self.cast.autoUnlock)
        self.command.assert_called_once_with("cast_lock 1 auto")
        self.state["cast_unlock"] = "auto"
        self.update({})
        self.assertTrue(self.cast.autoUnlock)
        self.assertFalse(self.cast.unlockPending)
        self.command.reset_mock()
        save_private_json(self.paths.runtime / "oplus-connectd-state.json", self.state | {"selection": 4})
        self.cast.setAutoUnlock(False)
        self.command.assert_not_called()
        self.state.update(selection=4, device_id="bb", cast_unlock=None)
        self.update({})
        self.assertFalse(self.cast.autoUnlock or self.cast.unlockAvailable)

    def launch(self, package="", game=False, screen=None):
        self.cast.start(package, game)
        command = self.command.call_args.args[0]
        self.assertTrue(command.startswith("cast {"))
        req = json.loads(command.split(" ", 1)[1])
        self.assertTrue(self.cast.pending)
        self.assertEqual((req["app"], req["game"]), (package, game))
        self.update(dict(windows=[*(screen or []), req]))
        self.assertFalse(self.cast.pending)
        self.viewer.assert_called()
        args = self.viewer.call_args.args[0]
        self.assertEqual(args[-4:], ["--cid", str(req["cid"]), "--instance", req["instance"]])
        return req

    def test_app_windows_coexist_and_old_viewer_cannot_control_a_reused_slot(self):
        self.assertEqual(len(self.cast.apps), 2)
        self.cast.start("x.unknown", False)
        self.command.assert_not_called()
        one = self.launch("org.test.reader")
        two = self.launch("org.test.notes", screen=[one])
        three = self.launch(screen=[two, one])
        self.assertEqual([w["cid"] for w in self.cast.windows], [0, 1, 2])
        self.assertTrue(self.cast.mirror)
        self.assertFalse(self.cast.game)
        self.command.reset_mock()
        self.cast.start("", True)
        self.command.assert_not_called()
        self.viewer.reset_mock()
        with self.enterContext(socket.socket(socket.AF_UNIX)) as sock:
            sock.bind(str(viewer_socket(self.paths, one["instance"])))
            sock.listen()
            sock.settimeout(1)
            self.cast.start(one["app"], False)
            with sock.accept()[0] as conn:
                self.assertEqual(conn.recv(100), b"show\n")
            self.command.assert_not_called()
            self.viewer.assert_not_called()
        self.cast.stop(one["instance"])
        self.command.assert_called_once_with(f"window {one['instance']} cast stop 1")
        self.update(dict(windows=[two, three]))
        self.command.reset_mock()
        self.cast.stop(one["instance"])
        self.command.assert_not_called()

    def test_toggle_all_requires_current_windows_and_epoch(self):
        one = self.launch("org.test.reader")
        two = self.launch(screen=[one])
        path = self.paths.runtime / "oplus-connectd-screen.json"
        save_private_json(path, dict(windows=[one, two]))
        with patch.object(self.cast, "_open") as call:
            self.cast.toggleAll()
            self.assertEqual([c.kwargs["minimize"] for c in call.call_args_list], [False, False])
            call.reset_mock()
            save_private_json(self.paths.runtime / f"view-state-{one['instance']}.json", True)
            self.cast.toggleAll()
            self.assertEqual([c.kwargs["minimize"] for c in call.call_args_list], [True, True])
            call.reset_mock()
            save_private_json(path, dict(windows=[one | {"instance": "a" * 16}, two]))
            self.cast.toggleAll()
            call.assert_called_once_with(self.cast.windows[0], minimize=False)
            call.reset_mock()
            save_private_json(self.paths.runtime / "oplus-connectd-state.json", self.state | {"selection": 5})
            self.cast.toggleAll()
            call.assert_not_called()

    def test_desktop_shortcut_ends_on_rebinding_device_change_or_last_window(self):
        # Stub the start method to avoid requesting real desktop permission.
        keys = self.cast.shortcuts
        with patch("cast_shortcuts.QProcess.start") as start:
            keys.setEnabled(True)
            start.assert_not_called()
            one = self.launch()
            keys.setEnabled(True)
            self.assertTrue(keys.active and keys.timeout.isActive())
            start.assert_called_once()
            self.assertEqual(start.call_args.args[1][-1], "Alt+W")
            self.cast.options.setKey("toggle", Qt.Key_Z, Qt.AltModifier.value)
            self.assertFalse(keys.active or keys.timeout.isActive())
            keys.setEnabled(True)
            self.update({})
            self.assertFalse(keys.active)
            self.update({"windows": [one]})
            keys.setEnabled(True)
            self.assertTrue(keys.active)
            self.state.update(selection=4)
            self.update({"windows": [one]})
            self.assertFalse(keys.active)

    def test_device_change_drops_late_catalog_and_screen(self):
        self.cast._job = job = object()
        self.cast.start("org.test.reader", False)
        request = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
        self.state.update(device_id="bb", selection=2, recent_apps=[])
        self.update(dict(windows=[request]))
        self.cast._finish(job, {"org.test.notes": {}})
        self.assertEqual(self.cast.apps, [])
        self.assertEqual(self.cast.windows, [])
        self.viewer.assert_not_called()
        self.assertFalse(self.cast.pending)
        self.assertFalse(self.cast.busy)

    def test_duplicate_audio_is_opt_in_and_only_valid_for_the_current_selection(self):
        self.ui.setAudioMode("both")
        self.command.assert_called_with("audio both")
        with patch("cast_controller.server_available", return_value=True):
            self.cast.setAdbBoth(True)
        request = self.launch()
        self.assertTrue(request["adb_both"])
        self.update(dict(windows=[request], adb_audio="receiving"))
        self.assertIn("正在接收", self.cast.audioHint)
        messages = []
        self.ui.toast.connect(messages.append)
        self.update(dict(windows=[request], adb_audio="missing_device"))
        self.assertIn("匹配", messages[-1])
        self.ui.setAudioMode("both")
        self.command.assert_called_with("audio both adb 1")
        self.ui.setAudioMode("phone")
        self.assertFalse(self.cast.adbBoth)
        self.command.assert_called_with("audio phone")
        self.ui.setAudioMode("both")
        with patch("cast_controller.server_available", return_value=True):
            self.cast.setAdbBoth(True)
        self.command.assert_called_with("audio both adb 1")
        self.state.update(selection=2, device_id="bb")
        self.update(dict(windows=[request], adb_audio="receiving"))
        self.assertFalse(self.cast.adbBoth or self.cast.audioHint)
        self.assertFalse(self.launch()["adb_both"])

    def test_missing_optional_usb_server_produces_actionable_error_before_launch(self):
        self.state.update(transport="usb", peer="127.0.0.1")
        self.update({})
        messages = []
        self.ui.toast.connect(messages.append)
        with patch.dict(os.environ, OPPO_SCRCPY_SERVER=str(self.paths.config / "missing")):
            self.cast.start("", False)
        self.command.assert_not_called()
        self.assertIn("prepare_cast_server.py", messages[-1])
        with patch("cast_controller.server_available", return_value=True):
            self.launch()

    def _mirror_drop(self):
        from mirror_viewer import MirrorWindow
        from PySide6.QtGui import QImage
        from PySide6.QtTest import QTest
        token = "0123456789abcdef"
        window = dict(cid=0, app="", game=False, selection=1, instance=token)
        screen = dict(windows=[window])
        self.state.update(file_ready=True, transfer_api=1, multi_device=True, cast_drop_api=1)
        self.ui._tracked = True
        self.ui._ready_peers = {"aa"}
        self.ui.data["fileReady"] = True
        self.update(screen)
        save_private_json(self.paths.runtime / "oplus-connectd-screen.json", screen)
        for name in ["privacy-0", "oplus-connectd-rotation-0"]:
            (self.paths.runtime / f"{name}.flag").write_text("0")
        self.enterContext(patch.object(NativePaths, "backend_available", return_value=True))
        self.enterContext(patch("mirror_viewer.H264SocketDecoder.start"))
        self.enterContext(patch("mirror_viewer.send_control"))
        viewer = MirrorWindow(self.paths, 0, instance=token)
        self.addCleanup(viewer.deleteLater)
        self.addCleanup(viewer.close)
        viewer.show()
        frame = QImage(600, 1200, QImage.Format.Format_RGB32)
        frame.fill(0xff445566)
        viewer.canvas._on_frame(frame)
        QTest.qWait(30)
        return viewer

    @staticmethod
    def _drag(viewer, path, x=None):
        from PySide6.QtCore import QPoint, QMimeData, QUrl
        from PySide6.QtGui import QDragEnterEvent, QDropEvent
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path))])
        canvas = viewer.canvas
        pos = canvas.mapTo(viewer, QPoint(x if x is not None else canvas.width() // 2, canvas.height() // 2))
        args = Qt.CopyAction | Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier
        start = QDragEnterEvent(pos.toPointF(), *args)
        viewer.dragEnterEvent(start)
        if not start.isAccepted():
            return False
        event = QDropEvent(pos, *args)
        viewer.dropEvent(event)
        return event.isAccepted() and event.dropAction() == Qt.CopyAction

    def test_viewer_fullscreen_restore_and_shortcut_toggle(self):
        from PySide6.QtTest import QTest
        viewer = self._mirror_drop()
        QTest.qWait(50)
        QTest.keyClick(viewer, Qt.Key_F11)
        self.assertTrue(viewer.isFullScreen())
        self.assertFalse(any(bar.isVisible() for bar in viewer._bars))
        QTest.keyClick(viewer, Qt.Key_Escape)
        self.assertFalse(viewer.isFullScreen())
        self.assertTrue(all(bar.isVisible() for bar in viewer._bars))
        viewer.showMaximized()
        viewer._toggle_fullscreen()
        viewer._toggle_fullscreen()
        self.assertTrue(viewer.isMaximized())
        with socket.socket(socket.AF_UNIX) as main:
            main.bind(str(self.paths.runtime / "ui.sock"))
            main.listen()
            main.settimeout(1)
            viewer._toggle_all()
            with main.accept()[0] as sock:
                self.assertEqual(json.loads(sock.recv(512)),
                                 dict(action="toggle-cast", instance=viewer.canvas.instance))

    def test_viewer_drop_through_private_socket_scales_position_and_never_retries(self):
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton
        from transfer_queue import TransferQueue
        viewer = self._mirror_drop()
        path = self.paths.runtime / "示例.txt"
        path.write_text("local file")
        self.assertTrue(self._drag(viewer, path))
        self.command.assert_not_called()
        box = viewer._drop_review
        box.width_box.setValue(1200)
        box.height_box.setValue(2400)
        box.findChild(QPushButton, "drop-app").click()
        QTest.qWait(90)
        self.assertIn("已请求投放", viewer.status_label.text())
        self.command.assert_called_once()
        text = self.command.call_args.args[0]
        self.assertTrue(text.startswith("cast_drop "))
        req = json.loads(text.removeprefix("cast_drop "))
        self.assertEqual((req["device"], req["selection"], req["instance"]), ("aa", 1, viewer.canvas.instance))
        self.assertAlmostEqual(req["x"], 600, delta=6)
        self.assertAlmostEqual(req["y"], 1200, delta=6)
        self.assertEqual(req["files"][0]["ino"], path.stat().st_ino)
        q = self.ui.transfer_queue
        self.assertEqual(q.jobs[0]["id"], req["id"])
        self.assertNotIn("instance", q.path.read_text())
        q.act(req["id"], "cancel")
        self.command.assert_called_with("peer aa cancel_transfer " + req["id"])
        restored = TransferQueue(self.ui)
        self.assertFalse(self.ui.transfers[0]["retry"])
        self.command.reset_mock()
        restored.act(req["id"], "retry")
        restored.tick(force=True)
        self.command.assert_not_called()

    def test_viewer_drop_can_use_independent_upload_without_enabling_download(self):
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton
        viewer = self._mirror_drop()
        self.state.update(file_ready=False, management_ready=True, verified_download_api=2, upload_api=1)
        self.state.pop("transfer_api")
        self.update(json.loads((self.paths.runtime / "oplus-connectd-screen.json").read_text()))
        self.ui.poll()
        self.command.reset_mock()
        path = self.paths.runtime / "示例.txt"
        path.write_text("local file")
        self.assertTrue(self.ui.uploadReady and not self.ui.fileReady)
        self.assertTrue(self._drag(viewer,path))
        box = viewer._drop_review
        box.width_box.setValue(1200)
        box.height_box.setValue(2400)
        box.findChild(QPushButton,"drop-app").click()
        QTest.qWait(110)
        self.assertIn("已请求投放", viewer.status_label.text())
        self.command.assert_called_once()
        self.ui.poll()
        self.assertEqual(self.ui.transfer_queue.jobs[0]["state"],"waiting")
        save_private_json(self.paths.runtime / "oplus-connectd-state.json",self.state | dict(upload_api=0))
        self.ui.poll()
        self.assertEqual(self.ui.transfer_queue.jobs[0]["state"],"interrupted")
        self.assertFalse(self._drag(viewer,path))

    def test_viewer_drop_rechecks_privacy_replacement_epoch_and_folder_mode(self):
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton
        viewer = self._mirror_drop()
        path = self.paths.runtime / "例子.txt"
        path.write_text("private")
        self.assertFalse(self._drag(viewer, path, 0))  # left letterbox
        self.assertTrue(self._drag(viewer, path))
        (self.paths.runtime / "privacy-0.flag").write_text("1")
        viewer._drop_review.check()
        self.assertIsNone(viewer._drop_review)
        self.assertFalse(self._drag(viewer, path))
        (self.paths.runtime / "privacy-0.flag").write_text("0")
        viewer.canvas._read_rotation()
        from PySide6.QtGui import QImage
        viewer.canvas._on_frame(QImage(600, 1200, QImage.Format.Format_RGB32))
        self.assertTrue(self._drag(viewer, path))
        path.write_text("changed after review")
        viewer._drop_review.submit("app")
        QTest.qWait(80)
        self.assertIn("未能发送", viewer.status_label.text())
        self.command.assert_not_called()
        folder = self.paths.runtime / "folder"
        folder.mkdir()
        self.assertTrue(self._drag(viewer, folder))
        box = viewer._drop_review
        self.assertIsNone(box.findChild(QPushButton,"drop-app"))
        box.submit("inbox")
        QTest.qWait(80)
        self.assertTrue(self.command.call_args.args[0].startswith("transfer "))
        self.command.reset_mock()
        self.assertTrue(self._drag(viewer, path))
        self.state.update(selection=2)
        self.update({})
        viewer._drop_review.submit("app")
        self.assertIsNone(viewer._drop_review)
        self.command.assert_not_called()

    def test_game_requires_exclusive_native_channel(self):
        self.state.update(transport="usb", peer="127.0.0.1")
        self.update({})
        self.cast.start("", True)
        self.command.assert_not_called()
        self.state.update(transport="lan", peer="192.0.2.1")
        self.update({})
        self.launch("", True)
        self.assertTrue(self.cast.game)
        self.command.reset_mock()
        self.cast.start("org.test.reader", False)
        self.command.assert_not_called()


class RealViewerTest(unittest.TestCase):
    def test_real_window_is_closed_when_instance_replaced_without_sending_stop(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = NativePaths(*(root / k for k in ("config", "run", "dl", "bin", "log")))
        paths.prepare()
        token = "0123456789abcdef"
        path = paths.runtime / "oplus-connectd-screen.json"
        window = dict(cid=2, instance=token, app="org.example.reader", game=False, selection=3)
        save_private_json(path, {"windows": [window]})
        with self.enterContext(socket.socket(socket.AF_UNIX)) as fake:
            fake.bind(str(paths.runtime / "oplus-connectd.sock"))
            fake.listen()
            fake.settimeout(.2)
            env = paths.environment() | dict(QT_QPA_PLATFORM="offscreen", XDG_CONFIG_HOME=str(root),
                                             XDG_RUNTIME_DIR=str(paths.runtime))
            proc = subprocess.Popen([sys.executable, str(ROOT / "src/mirror_viewer.py"),
                                    "--cid", "2", "--instance", token], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                address = viewer_socket(paths, token)
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline and proc.poll() is None and not address.is_socket():
                    time.sleep(.05)
                self.assertTrue(address.is_socket(), proc.stderr.read() if proc.poll() is not None else "")
                state = f"view-state-{token}.json"

                def visible(expected):
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline and paths.read_json(state) is not expected:
                        time.sleep(.02)
                    self.assertIs(paths.read_json(state), expected)
                    self.assertEqual((paths.runtime / state).stat().st_mode & 0o777, 0o600)

                def send(*parts):
                    with socket.socket(socket.AF_UNIX) as ctrl:
                        ctrl.connect(str(address))
                        for part in parts:
                            ctrl.sendall(part)
                            time.sleep(.02)

                visible(True)
                send(b"hi", b"de\n")
                visible(False)
                send(b"invalid\n")
                send(b"sho")
                visible(False)
                send(b"show\n")
                visible(True)
                save_private_json(path, {"windows": [window | {"instance": "a" * 16}]})
                self.assertEqual(proc.wait(timeout=5), 0)
                self.assertFalse((paths.runtime / state).exists())
                while True:
                    try:
                        with fake.accept()[0] as conn:
                            self.assertFalse(conn.recv(256))
                    except TimeoutError:
                        break
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stderr.close()

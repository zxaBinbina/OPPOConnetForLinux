"""The Qt owner is bound to a single route, keyboard focus and portal activation."""
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from key_mouse import KeyMouse, PREFERENCES, owner
from native_backend import NativePaths, save_private_json


class Desktop(QObject):
    toast = Signal(str)
    _active_device, _selection = "aa", 1
    castActive = expandActive = False
    cast = type("Cast", (), dict(pending=False))


class Keyboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["keyboard", "-platform", "offscreen"])

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ui = Desktop()
        self.ui.paths = NativePaths(*(root / k for k in ("config", "run", "dl", "bin", "log")))
        self.ui.paths.prepare()
        self.ui.command = MagicMock(return_value=True)
        self.ui.write_file_request = MagicMock(return_value=True)
        self.state = dict(device_id="AA", connected=True, multi_device=True, key_mouse_api=1, selection=1,
                          transport="lan", peer="192.0.2.2")
        self.write(**self.state)
        self.link = KeyMouse(self.ui)
        self.link.sync(self.state)
        self.addCleanup(self.link.stop)
        self.peer = self.enterContext(socket.socket(socket.AF_UNIX))
        self.peer.settimeout(1)
        self.process = self.enterContext(patch("key_mouse.QProcess")).return_value

    def write(self, **changes):
        save_private_json(self.ui.paths.runtime / "oplus-connectd-state.json", self.state | changes)

    def connect(self, edge=False):
        if edge:
            self.assertTrue(self.link.configure(4, True, 50))
        self.link.start()
        self.assertTrue(self.link.running)
        req = json.loads(self.ui.command.call_args.args[0].partition(" ")[2])
        self.peer.connect(str(self.ui.paths.runtime / f"kms-{req['instance']}.sock"))
        self.event("ready")
        self.assertTrue(self.link.ready)
        if edge:
            self.process.start.assert_called_once()
            self.feed(dict(action="ready"))
            self.assertTrue(self.link.edgeReady)
        else:
            self.process.start.assert_not_called()

    def event(self, name, **data):
        self.peer.sendall((json.dumps(dict(event=name, **data)) + "\n").encode())
        QTest.qWait(25)

    def feed(self, *events):
        self.process.canReadLine.side_effect = [True] * len(events) + [False]
        self.process.readLine.side_effect = [(json.dumps(event) + "\n").encode() for event in events]
        self.process.bytesAvailable.return_value = 0
        self.process.write.return_value = 12
        self.link._portal_data(self.process)

    def actions(self):
        return [json.loads(raw) for raw in self.peer.recv(4096).splitlines()]

    def verify(self, files, **changes):
        request = self.ui.write_file_request.call_args.args[0]
        self.assertEqual(request["api"], "file.info.search")
        self.assertEqual(request["body"]["list"], [f["uri"] for f in files])
        rows = [dict(filePath=f["uri"], fileName=f["name"], fileType="unknown",
                     folderItem=0, fileSize=f["size"], lastModifyDate="2027/01/01 18:30:00") for f in files]
        rows[0].update(changes)
        reply = dict(deviceId="AA", api="file.info.search", result=dict(result=json.dumps(rows)))
        return self.link.drop.details(request["sessionId"], reply)

    def test_only_supported_sessions_start_and_route_cannot_change(self):
        for values in (dict(multi_device=False), dict(connected=False), dict(selection=True),
                       dict(key_mouse_api=True), dict(key_mouse_api=0), dict(device_id="")):
            self.assertIsNone(owner(self.state | values))
        for stale in (dict(device_id="ab"), dict(selection=3), dict(peer="192.0.2.3"), dict(transport="usb")):
            self.write(**stale)
            self.link.start()
        self.write()
        self.ui.castActive = True
        self.link.start()
        self.ui.command.assert_not_called()
        self.ui.castActive = False
        self.connect()
        self.assertTrue(self.link.takeControl())
        self.link.sync(self.state | dict(transport="usb"))
        self.assertFalse(self.link.focused)
        self.assertFalse(self.link.running)
        self.assertEqual([a["action"] for a in self.actions()], ["enter", "stop"])

    def test_portal_loss_releases_held_keys_and_permits_window_fallback(self):
        self.connect(True)
        self.feed(dict(action="enter", side=1, fraction=.75, activation=12),
                  dict(action="key", activation=11, vk=65, down=True),
                  dict(action="key", activation=12, vk=160, down=True))
        self.assertFalse(self.link.inWindow)
        self.assertFalse(self.link.takeControl())
        self.link.leaveWindow()
        self.assertTrue(self.link.focused)
        self.link._portal_end(self.process)
        self.assertFalse(self.link.focused)
        self.assertFalse(self.link.edgeReady)
        self.assertTrue(self.link.takeControl())
        self.link.move(1, -1)
        self.link.move(1, -1)
        self.link.key(Qt.Key_F12, 0, True)
        self.link.key(Qt.Key_A, 0, True)
        self.assertEqual(self.actions(), [
            dict(action="enter", side=1, fraction=.75), dict(action="key", vk=160, down=True),
            dict(action="leave"), dict(action="enter", side=0, fraction=.5),
            dict(action="motion", x=1, y=-1), dict(action="leave")])
        self.event("ready")
        self.process.start.assert_called_once()
        self.assertIn("未启用", self.link.status)

    def test_manual_focus_rejects_overlay_and_phone_return_is_scoped(self):
        self.connect(True)
        self.assertTrue(self.link.takeControl())
        self.feed(dict(action="enter", activation=3, side=1, fraction=.1),
                  dict(action="key", activation=3, vk=65, down=True))
        self.process.write.assert_called_once_with(b"return 3 0.500000\n")
        self.link.leaveWindow()
        self.feed(dict(action="enter", activation=9, side=0, fraction=.4),
                  dict(action="leave", activation=3))
        self.event("returned", fraction=.6)
        self.process.write.assert_called_with(b"return 9 0.600000\n")
        self.assertFalse(self.link.focused)
        self.assertEqual([a["action"] for a in self.actions()], ["enter", "leave", "enter"])
        self.peer.close()
        QTest.qWait(30)
        self.assertFalse(self.link.running)
        self.process.closeWriteChannel.assert_called_once()

    def test_settings_are_private_and_immutable_during_capture(self):
        self.assertFalse(self.link.configure(5, True, 120))
        self.assertFalse(self.link.configure(0, True, 0))
        self.connect(True)
        self.assertFalse(self.link.configure(0, False, 200))
        self.assertEqual((self.ui.paths.config / PREFERENCES).stat().st_mode & 0o777, 0o600)
        other = KeyMouse(self.ui)
        self.assertEqual((other.side, other.edge, other.speed), (4, True, 50))
        self.event("waiting")
        self.assertFalse(self.link.running)
        self.assertFalse(self.link.takeControl())

    def test_broken_pipe_and_oversize_frames_close_the_connection(self):
        self.connect()
        self.peer.sendall(b"A" * 17000)
        QTest.qWait(25)
        self.assertFalse(self.link.running)
        self.assertFalse(self.link.ready)

    def test_phone_drop_waits_for_consent_and_a_matching_live_ack(self):
        self.ui.fileReady = self.ui._tracked = True
        self.ui.active_file_device = MagicMock(return_value="aa")
        self.ui.format_size = str
        self.ui.transfer_queue = MagicMock()
        self.connect()
        item = dict(uri="/storage/emulated/0/a", name="a", size=12)
        for bad in (dict(name="b"), dict(size=False), dict(uri="/storage/emulated/0/Android/data/a"),
                    dict(uri="/storage/emulated/0/../a"), dict(uri="content://test/a")):
            self.event("drop_offer", task="P1", files=[item | bad])
            self.assertFalse(self.link.drop.pending)
            self.assertEqual(self.actions()[0]["decision"], "cancel")
        self.event("drop_offer", task="P2", files=[item])
        self.assertTrue(self.link.drop.pending)
        self.assertFalse(self.link.takeControl())
        self.event("drop_accepted", task="P2")
        self.link.drop.accept()
        self.link.drop.accept()
        self.assertEqual(self.actions(), [dict(action="drop", task="P2", decision="accept")])
        self.event("drop_accepted", task="P3")
        self.write(selection=3)
        self.event("drop_accepted", task="P2")
        self.assertEqual(self.actions()[0]["decision"], "cancel")
        self.ui.transfer_queue.add.assert_not_called()

    def test_one_off_drop_requires_distinct_consent_for_one_file_and_live_route(self):
        self.ui._tracked = False
        self.ui.verifiedDownloadReady = True
        self.ui.fileReady = False
        self.ui.active_file_device = MagicMock(return_value="aa")
        self.ui.format_size = str
        self.ui.transfer_queue = MagicMock()
        self.ui.transfer_queue.add.side_effect = lambda *args, on_queued, **kwargs: on_queued(["1"])
        self.state.update(file_ready=False, management_ready=True, verified_download_api=2)
        self.write()
        self.connect()
        files = [dict(uri="/storage/emulated/0/" + name, name=name, size=0) for name in ("空", "b")]
        self.event("drop_offer", task="P1", files=files)
        self.assertFalse(self.link.drop.pending)
        self.assertEqual(self.actions()[0]["decision"], "cancel")
        self.event("drop_offer", task="P2", files=files[:1])
        self.link.sync(self.state)
        self.assertTrue(self.link.drop.needsVerification)
        self.link.drop.accept()
        self.assertTrue(self.link.drop.pending)
        self.link.drop.verifyAndAccept()
        self.assertEqual(self.actions()[0]["decision"], "accept")
        self.link.sync(self.state | {"management_ready": False})
        self.assertEqual(self.actions()[0]["decision"], "cancel")
        self.event("drop_accepted", task="P2")
        self.ui.transfer_queue.add.assert_not_called()
        self.event("drop_offer", task="P3", files=files[:1])
        self.link.drop.verifyAndAccept()
        self.assertEqual(self.actions()[0]["decision"], "accept")
        self.event("drop_accepted", task="P3")
        self.ui.transfer_queue.add.assert_not_called()
        self.assertTrue(self.verify(files[:1]))
        self.ui.active_file_device.assert_called_with(verified_download=True)
        self.ui.transfer_queue.add.assert_called_once()
        self.assertTrue(self.ui.transfer_queue.add.call_args.kwargs["verify_adb"])
        self.link.sync(self.state)
        self.link.drop.completed(dict(id="1", state="done", saved="空", device="aa", path=files[0]["uri"]))
        self.assertEqual(self.actions()[0]["decision"], "saved")
        self.assertFalse(self.link.drop.needsVerification)
        self.event("drop_offer", task="P4", files=files[:1])
        self.ui.fileReady = True
        self.ui._tracked = True
        self.link.drop.verifyAndAccept()
        self.assertEqual(self.actions()[0]["decision"], "cancel")
        self.event("drop_offer", task="P5", files=files[:1])
        self.link.drop.verifyAndAccept()
        self.assertTrue(self.link.drop.pending)
        from dataclasses import replace
        self.ui.paths = replace(self.ui.paths, downloads=self.ui.paths.downloads / "new")
        self.link.drop.accept()
        self.assertEqual(self.actions()[0]["decision"], "cancel")
        self.ui.transfer_queue.add.assert_called_once()

    def test_drag_rechecks_the_manifest_before_a_download_and_retires_old_queries(self):
        self.ui.fileReady = self.ui._tracked = True
        self.ui.active_file_device = MagicMock(return_value="aa")
        self.ui.format_size = str
        self.ui.transfer_queue = MagicMock()
        self.connect()
        name = "report.v2.txt"
        files = [dict(uri="/storage/emulated/0/" + name, name=name, size=8)]
        for i, change in enumerate((dict(fileSize=7), dict(fileType="files"), dict(folderItem=False),
                                    dict(fileName="other"), dict(fileFormat="pdf"), dict(fileType=""),
                                    dict(isDir=False, isFolder=True), dict(lastModifyDate=""), "timeout", "cancel")):
            task = f"P{i}"
            self.event("drop_offer", task=task, files=files)
            self.link.drop.accept()
            self.assertEqual(self.actions()[0]["decision"], "accept")
            self.event("drop_accepted", task=task)
            request = self.ui.write_file_request.call_args.args[0]
            self.assertFalse(self.link.drop.details("previous", {}))
            self.assertTrue(self.link.drop.details(request["sessionId"], dict(request, deviceId="other")))
            if change == "timeout":
                self.link.drop._timeout()
            elif change == "cancel":
                self.link.drop.cancel()
            else:
                self.assertTrue(self.verify(files, **change))
            self.assertEqual(self.actions()[0]["decision"], "cancel" if change == "cancel" else "failed")
            self.assertFalse(self.verify(files))
            self.ui.transfer_queue.add.assert_not_called()

    def test_drag_replies_track_all_queue_ids_and_propagate_cancel(self):
        self.ui.fileReady = self.ui._tracked = True
        self.ui.active_file_device = MagicMock(return_value="aa")
        self.ui.format_size = str
        self.ui.transfer_queue = MagicMock()
        self.ui.transfer_queue.add.side_effect = lambda *args, on_queued, **kwargs: on_queued(["1", "2"])
        self.connect()
        files = [dict(uri="/storage/emulated/0/" + name, name=name, size=0) for name in ("空", "b")]
        self.event("drop_offer", task="P4", files=files)
        self.link.drop.accept()
        self.assertEqual(self.actions()[0]["decision"], "accept")
        self.event("drop_accepted", task="P4")
        self.ui.transfer_queue.add.assert_not_called()
        self.assertTrue(self.verify(files))
        self.ui.transfer_queue.add.assert_called_once()
        self.assertFalse(self.ui.transfer_queue.add.call_args.kwargs["verify_adb"])
        self.link.drop.completed(dict(id="1", state="cancelled"))
        self.link.drop.completed(dict(id="another", state="failed"))
        self.link.drop.completed(dict(id="2", state="done", path=files[1]["uri"], saved="b", device="aa"))
        self.assertEqual(self.actions(), [dict(action="drop", task="P4", decision="cancel")])
        self.event("drop_offer", task="P5", files=files)
        self.event("drop_closed", task="P5")
        self.link.drop.accept()
        self.event("drop_accepted", task="P5")
        self.ui.transfer_queue.add.assert_called_once()

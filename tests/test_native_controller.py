from pathlib import Path
import json
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths, PHONE_ROOT, file_command
from native_controller import NativeController


class StartupReconnectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["native-tests", "-platform", "offscreen"])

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

    def test_cloud_notes_page_dedup_and_stale_chooser_are_account_scoped(self):
        import time
        from PySide6.QtTest import QTest
        c = self.controller
        c.timer.stop()
        c.account_store.save_session(dict(token="local", expirationDate=time.time() + 1000))
        search = c.noteSearch
        def note(number):
            return dict(note=dict(recordId=number, rawTitle="行程"),
                        dataTypeExtra=dict(attachmentId=number, attachmentTypeStr="TYPE_WEB_CARD",
                                           fileName="网页卡片.txt"), highlightFields=dict(fileContent=["<title>路线</title>"]))
        def wait(obj):
            for _ in range(100):
                QTest.qWait(15)
                if not obj.busy:
                    return
            self.fail("Cloud notes job did not finish")
        with patch("notes_search.search_page", side_effect=[
                ([note(1), note(1)], True), ([note(1), note(2)], False), ([note(3)], False)]) as fetch:
            search.start("notes", "行程")
            wait(search)
            first = search.revision
            self.assertEqual(len(search.results), 1)
            search.nextPage()
            wait(search)
            self.assertEqual(len(search.results), 2)
            self.assertEqual([call.args[4] for call in fetch.call_args_list], [0, 1])
            self.assertEqual(fetch.call_args_list[0].args[3], fetch.call_args_list[1].args[3])
            search.start("attachments", "行程")
            wait(search)
        other = self.paths.config.parent / "save-as"
        other.mkdir()
        url = QUrl.fromLocalFile(str(other))
        for rev, indices, folder in ((first, [0], url), (search.revision, [0.5], url),
                                     (search.revision, [True], url), (search.revision, [0, 7], url),
                                     (search.revision, [0], QUrl("file://other/tmp/folder"))):
            search.save(rev, indices, folder)
            self.assertFalse(search.downloads.busy)
        search.save(search.revision, [0.0, 0], url)
        search.clear()
        wait(search.downloads)
        self.assertEqual([p.name for p in other.iterdir()], ["网页卡片.txt"])
        self.assertTrue(search.downloads.canOpen)
        c.account_store.clear_session()
        search.check_account(None)
        self.assertFalse(search.downloads.canOpen)
        self.assertFalse(search.downloads.hint)

    def test_cloud_download_cancel_continues_to_work_after_leaving_results(self):
        import time
        import threading
        from PySide6.QtTest import QTest
        c = self.controller
        c.timer.stop()
        c.account_store.save_session(dict(token="synthetic", expirationDate=time.time() + 1000))
        job = c.noteSearch.downloads
        entered = threading.Event()
        records = [dict(dataTypeExtra=dict(fileName="doc.txt", url=f"file/{i}", fileSize=8)) for i in range(2)]
        def paused(session, record, folder, stop, *, progress, **kw):
            progress(4, 8, True)
            entered.set()
            stop.wait(2)
        with patch("note_downloads.download", side_effect=paused) as download:
            job.start(records, "synthetic")
            self.assertTrue(entered.wait(2))
            c.noteSearch.clear()
            QTest.qWait(40)
            self.assertTrue(job.busy)
            self.assertEqual(job.progress, 0.25)
            job.cancel()
            for _ in range(100):
                QTest.qWait(10)
                if not job.busy:
                    break
            self.assertFalse(job.busy)
            self.assertIn("已停止", job.hint)
            self.assertFalse(job.canRetry)
            download.assert_called_once()

    def test_nearby_refresh_fragments_timeout_and_stale_rows(self):
        from PySide6.QtTest import QTest
        from nearby_devices import UNAVAILABLE
        self.controller.timer.stop()
        nearby = self.controller.nearby
        token = "abc5" * 8
        item = dict(token=token, name="我的平板", tablet=True, paired=False, lan=True)
        nearby.search()
        QTest.qWait(20)
        with self.listener.accept()[0] as connection:
            connection.settimeout(.2)
            self.assertEqual(connection.recv(1024), b"discovery search\n")
            reply = json.dumps(dict(nearby=1, devices=[
                dict(item, account_digest="PRIVATE", address="private", ip="private"), item,
                dict(item, token="a\nconnect usb"), dict(item, token="f"*32, paired=1),
            ])).encode() + b"\n"
            connection.sendall(reply[:26])
            QTest.qWait(15)
            self.assertTrue(nearby.busy)
            self.assertEqual(nearby.devices, [])
            connection.sendall(reply[26:])
            QTest.qWait(20)
        self.assertEqual(nearby.devices, [item])
        self.assertFalse(nearby.busy)
        with patch.object(self.controller, "command", return_value=True) as command:
            with patch("nearby_devices.monotonic", return_value=nearby._seen + 10):
                nearby.requestConnection(token)
            nearby.requestConnection("abc")
            command.assert_not_called()
            nearby.requestConnection(token)
            nearby.requestConnection(token)
            command.assert_called_once_with("connect nearby " + token)
        nearby._timeout.setInterval(70)
        nearby._request()
        QTest.qWait(15)
        with self.listener.accept()[0] as connection:
            connection.settimeout(.2)
            self.assertEqual(connection.recv(1024), b"discovery nearby\n")
            QTest.qWait(100)
        self.assertEqual(nearby.hint, UNAVAILABLE)
        self.assertEqual(nearby.devices, [])
        self.assertFalse(nearby._poll.isActive())

    def test_nearby_rejects_legacy_or_oversized_responses_and_tracks_lan_approval(self):
        from PySide6.QtTest import QTest
        from nearby_devices import MAX_REPLY, UNAVAILABLE
        self.controller.timer.stop()
        nearby = self.controller.nearby
        for reply in (b"{}\n", b"x"*(MAX_REPLY + 1), b'{"nearby":true,"devices":[]}\n', b'invalid\n'):
            nearby.search()
            QTest.qWait(15)
            with self.listener.accept()[0] as connection:
                connection.settimeout(.2)
                self.assertEqual(connection.recv(1024), b"discovery search\n")
                connection.sendall(reply)
                QTest.qWait(30)
            self.assertEqual(nearby.hint, UNAVAILABLE)
            self.assertFalse(nearby.busy)
        path = self.paths.runtime / "oplus-connectd-connection.json"
        path.write_text(json.dumps(dict(seq=5, status="lan_confirm")))
        self.controller._connection_result(True)
        self.assertTrue(self.controller.connecting)
        self.assertIn("确认", self.controller.connectionHint)
        path.write_text(json.dumps(dict(seq=6, status="nearby_lost")))
        self.controller._connection_result(True)
        self.assertFalse(self.controller.connecting)
        self.assertIn("重新搜索", self.controller.connectionHint)

    def test_file_observer_coalesces_changes_and_preserves_the_page_while_busy(self):
        from PySide6.QtNetwork import QLocalSocket
        c = self.controller
        c.timer.stop()
        c.data.update(running=True, multiDevice=True, managementReady=True, connected=True, pageNumber=3,
                      fileCategory=0, remotePath=PHONE_ROOT + "/Download")
        c._active_device, c._selection = "020304050607", 15
        watch = c.fileWatch
        message = dict(api="file.recently.list", deviceId=c._active_device, selection=15,
                       changedFolders=[c.remotePath])
        now = [0.]
        api = {"file_watch_api": 1}
        with patch.object(c.oshare, "state", return_value=QLocalSocket.ConnectedState), \
             patch.object(c, "request_files", return_value=True) as refresh, \
             patch.object(c, "command", return_value=True) as cmd, \
             patch.object(c.fileMetadata, "refresh") as counts, \
             patch("phone_watch.monotonic", side_effect=lambda: now[0]):
            watch.view(True, False)
            watch.tick({})
            cmd.assert_not_called()
            watch.tick(api)
            first = cmd.call_args.args[0]
            self.assertRegex(first, r"^file_watch 15 [0-9a-f]{16} on$")
            for other in (dict(deviceId="other"), dict(selection=16), dict(changedFolders=None)):
                c.oshare.readAll = lambda: (json.dumps(message | other) + "\n").encode()
                c.read_oshare()
            self.assertFalse(watch.dirty)
            self.assertTrue(watch.handle(message | dict(changedFolders=[PHONE_ROOT])))
            now[0] += 1
            watch.tick(api)
            counts.assert_called_once()
            refresh.assert_not_called()
            for i in range(20):
                now[0] += .1
                watch.handle(message)
                watch.tick(api)
            self.assertTrue(watch.dirty)
            refresh.assert_not_called()
            watch.view(True, True)
            now[0] += 2
            watch.tick(api)
            refresh.assert_not_called()
            self.assertEqual(counts.call_count, 2)
            watch.view(True, False)
            c.data["fileBusy"] = True
            now[0] += 3
            watch.tick(api)
            refresh.assert_not_called()
            c.data["fileBusy"] = False
            watch.tick(api)
            refresh.assert_called_once_with(3)
            self.assertFalse(watch.dirty)
            self.assertEqual(cmd.call_args.args[0], first)
            watch.handle(message)
            watch.view(False, False)
            self.assertFalse(watch.dirty)
            self.assertEqual(cmd.call_args.args[0], first[:-2] + "off")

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

    def _video(self):
        c = self.controller
        c.timer.stop()
        c._active_device, c._selection = "aa", 81
        c.data.update(connected=True, managementReady=True, multiDevice=True, fileReady=False)
        state = dict(device_id="AA", connected=True, multi_device=True, selection=81,
                     management_ready=True, file_ready=False, video_preview_api=1)
        file = self.paths.runtime / "oplus-connectd-state.json"
        file.write_text(json.dumps(state))
        video = c.phoneVideo
        video.sync(state)
        item = dict(path=PHONE_ROOT + "/DCIM/试拍.MP4", name="试拍.MP4", size=12345678, is_dir=False, recycleId=23)
        c.update(c.filesChanged, files=[item])
        return c, video, item, state, file

    def _open_video(self, c):
        c.openEntry(0)
        with self.listener.accept()[0] as conn:
            raw = conn.recv(4096).decode()
        self.assertTrue(raw.startswith("peer aa video_preview "), raw)
        req = json.loads(raw.split(" ", 3)[-1])
        self.assertEqual((req["path"], req["selection"], req["size"]), (c.files[0]["path"],81,12345678))
        client = self.enterContext(socket.socket(socket.AF_UNIX))
        client.settimeout(.3)
        client.connect(str(self.paths.runtime / ("video-" + req["key"] + ".sock")))
        return client

    def test_streaming_requires_current_permission_and_never_enters_download_queue(self):
        from PySide6.QtTest import QTest
        c, video, item, state, file = self._video()
        self.assertTrue(video.playable(0, c.fileRevision))
        self.assertFalse(video.playable(0, c.fileRevision - 1))
        for change in (dict(size=10), dict(name="假名.mp4"), dict(path="/etc/试拍.MP4"),
                       dict(path=PHONE_ROOT + "/Android/data/试拍.MP4"), dict(size=0), dict(is_dir=True)):
            self.assertFalse(video.eligible(item | change))
        dismissed = []
        video.dismissed.connect(lambda: dismissed.append(True))
        stream = self._open_video(c)
        endpoint = "/"+ "a"*32 + "/clip.mp4"
        reply = (json.dumps(dict(path=endpoint, port=55555)) + "\n").encode()
        stream.sendall(reply[:8])
        QTest.qWait(15)
        self.assertFalse(video.url)
        stream.sendall(reply[8:])
        QTest.qWait(30)
        self.assertEqual(video.url, "http://127.0.0.1:55555" + endpoint)
        self.assertFalse(video.timeout.isActive())
        self.assertFalse(video.download())
        video.sync(state | dict(selection=82))
        self.assertTrue(dismissed)
        self.assertFalse(video.url)
        self.assertFalse(stream.recv(50))
        self.assertFalse(c.transfer_queue.jobs)
        video.sync(state)
        file.write_text(json.dumps(state | dict(management_ready=False)))
        self.assertFalse(video.start(item))
        with self.assertRaises(TimeoutError):
            self.listener.accept()

    def test_no_foreign_url_and_retry_or_close_only_current_view(self):
        from PySide6.QtTest import QTest
        c, video, _, state, _ = self._video()
        for invalid in ({"port":4444, "path":"//somewhere/clip.mp4"}, {"port":80,"path":"/"+"0"*32+"/clip.avi"},
                        {"port":50000,"path":"/"+"c"*32+"/clip.mp4","host":"foreign"}, None):
            stream = self._open_video(c)
            stream.sendall((json.dumps(invalid)+"\n").encode())
            QTest.qWait(35)
            self.assertTrue(video.error)
            self.assertFalse(video.url)
            self.assertFalse(stream.recv(30))
        stream = self._open_video(c)
        QTest.qWait(30)
        stream.close()
        QTest.qWait(30)
        self.assertTrue(video.error)
        with patch.object(c, "command", return_value=True) as command:
            video.retry()
            self.assertTrue(video.timeout.isActive())
            command.assert_called_once()
            video.timeout.timeout.emit()
            self.assertIn("超时", video.error)
            self.assertFalse(list(self.paths.runtime.glob("video-*.sock")))
        video.stop()
        video.sync(state | dict(video_preview_api=True))
        self.assertFalse(video.available)

    def test_drop_rechecks_identity_and_rejects_nonlocal_urls(self):
        c = self.controller
        c.data.update(connected=True, fileReady=True)
        c._active_device = "a"
        c._selection = 1
        self.assertTrue(c.beginDrop())
        c._selection += 1
        with patch.object(c, "command") as command:
            self.assertFalse(c.finishDrop([QUrl.fromLocalFile(str(self.paths.runtime))], ""))
            for url in ("https://example.org", "file://remote/tmp"):
                self.assertTrue(c.beginDrop())
                self.assertFalse(c.finishDrop([QUrl(url)], ""))
            command.assert_not_called()

    def test_connection_signal_only_when_new_peer_joins(self):
        c = self.controller
        calls = []
        c.connectionAdded.connect(lambda: calls.append(c.onlineCount))
        self.enterContext(patch.object(c, "refreshRemoteStatus"))
        self.enterContext(patch.object(c, "_sync_account_state"))
        self.enterContext(patch.object(c.process, "state", return_value=c.process.ProcessState.Running))
        def publish(*devices):
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(
                dict(connected=bool(devices), device_id=devices[0] if devices else "", multi_device=True,
                     devices=[dict(device_id=k) for k in devices])))
            c.poll()
        publish("aa")
        publish("aa", "bb")
        publish("bb", "aa")
        publish("bb")
        publish("aa")
        publish()
        publish("aa")
        self.assertEqual(calls, [2, 1, 1])

    def test_clipboard_settings_preserve_disabled_auto_connect(self):
        self.controller.setAutoConnect(False)
        self.paths.save_preferences(clipboard=False, notifications=True)
        preferences = json.loads((self.paths.config / "config.json").read_text())
        self.assertFalse(preferences["Automaticdeviceconnection"])

    def test_new_file_actions_bind_to_an_unexpired_path_on_the_selected_peer(self):
        import time
        c = self.controller
        c.data.update(connected=True, managementReady=True, fileReady=True, multiDevice=True)
        c._active_device, c._selection, c._tracked = "aa", 3, True
        state = dict(connected=True, device_id="AA", multi_device=True, file_ready=True, selection=3)
        session = self.paths.runtime / "oplus-connectd-state.json"
        session.write_text(json.dumps(state))
        item = dict(id="1"*32, path="/storage/emulated/0/DCIM/测试.jpg", name="测试.jpg",
                    selection=3, pending=False, time=int(time.time()), size=765)
        snapshot = self.paths.runtime / "oplus-connectd-new-files.json"
        snapshot.write_text(json.dumps([item, item | dict(id="2"*32, selection=2), None,
                                        item | dict(id="3"*32, path="/storage/emulated/0/Android/data/测试.jpg"),
                                        item | dict(id="4"*32, time=1),
                                        item | dict(id="5"*32, name="不同.jpg")]))
        c.incomingFiles.sync()
        self.assertEqual([row["id"] for row in c.incomingFiles.items], [item["id"]])
        with patch.object(c.transfer_queue, "add", return_value=True) as add:
            self.assertTrue(c.incomingFiles.act(item["id"], "preview"))
            add.assert_called_once_with("预览", [item["path"]], device="aa", verify_adb=False)
            session.write_text(json.dumps(state | dict(selection=4)))
            self.assertFalse(c.incomingFiles.act(item["id"], "download"))
            c.incomingFiles.sync(state=state)
            session.write_text(json.dumps(state | dict(phone_switches={"new": False})))
            self.assertFalse(c.incomingFiles.act(item["id"], "download"))
            self.assertFalse(c.incomingFiles.items)
            session.write_text(json.dumps(state))
            c.incomingFiles.sync()
            snapshot.write_text(json.dumps([item | dict(path="/storage/emulated/0/other/测试.jpg")]))
            self.assertFalse(c.incomingFiles.act(item["id"], "download"))
            add.assert_called_once()
        c.data["fileReminders"] = False
        c.incomingFiles.sync()
        self.assertFalse(c.incomingFiles.items)

    def _screen_offer(self, mode, token="a" * 32):
        import time
        from screen_request import SNAPSHOT
        c = self.controller
        c.timer.stop()
        c.data.update(connected=True, multiDevice=True, transport="lan")
        c._active_device, c._selection = "020304050607", 12
        state = dict(connected=True, multi_device=True, transport="lan", key_mouse_api=1, screen_request_api=1,
                     device_id=c._active_device, selection=12, expand_api=2)
        item = dict(mode=mode, device=c._active_device, selection=12, token=token, expires=time.time_ns() // 1_000_000 + 29000)
        (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
        (self.paths.runtime / SNAPSHOT).write_text(json.dumps(item))
        c.cast.sync(state, {})
        c.keyMouse.sync(state)
        c.share.sync(state, {})
        c.screenRequest.sync(state)
        self.assertEqual(c.screenRequest.token, token)
        return state, item

    def test_sync_requests_require_a_current_explicit_off_state_and_phone_receipt(self):
        c = self.controller
        c.timer.stop()
        c.data.update(connected=True, multiDevice=True)
        c._active_device, c._selection = "020304050607", 5
        state = dict(connected=True, multi_device=True, selection=5, device_id=c._active_device,
                     sync_request_api=1, device_type=8, phone_switches=dict(
                         notifications=True, clipboard=False, new=0, handoff=False))
        path = self.paths.runtime / "oplus-connectd-state.json"
        path.write_text(json.dumps(state))
        sync = c.phoneSync
        sync.sync(state)
        self.assertEqual(sync.available, ["clipboard", "handoff"])
        sync.request("new")
        sync.request("notifications")
        sync.request("handoff\nother")
        sync.request("clipboard")
        sync.request("handoff")
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"peer 020304050607 sync_request 5 clipboard\n")
        self.assertEqual(sync.pending, "clipboard")
        self.assertIn("clipboard", sync.available)
        notices = []
        c.toast.connect(notices.append)
        sync.sync(state)
        self.assertEqual(sync.pending, "clipboard")
        state["phone_switches"]["clipboard"] = True
        sync.sync(state)
        self.assertEqual(sync.pending, "")
        self.assertEqual(notices, ["设备已开启剪贴板同步"])
        state["selection"] = 6
        path.write_text(json.dumps(state))
        sync.request("handoff")
        with self.assertRaises(TimeoutError):
            self.listener.accept()
        self.assertFalse(sync.available)
        c._selection = 6
        state.update(device_type=10, phone_switches=dict(clipboard=False, handoff=False))
        path.write_text(json.dumps(state))
        sync.sync(state)
        self.assertEqual(sync.available, ["clipboard"])
        with patch("phone_sync.monotonic", return_value=20):
            sync.request("clipboard")
            self.assertEqual(sync.pending, "clipboard")
        with patch("phone_sync.monotonic", return_value=50):
            sync.sync(state)
        self.assertEqual(sync.pending, "")
        self.assertIn("尚未收到", notices[-1])
        sync.sync(dict(state, sync_request_api=True))
        self.assertFalse(sync.available)

    def test_manual_screen_starts_recheck_the_current_devices_reported_limits(self):
        c = self.controller
        state, _ = self._screen_offer("phone")
        switches = dict(cast=False, game=False, keyboard=False, expand=False)
        c.update(c.connectionChanged, devices=[dict(name="手机", connected=True, switches=switches)])
        self.assertTrue(all(c.screenRestrictions.values()))
        state.update(phone_switches=switches)
        (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
        c.screenRequest.sync(state)
        self.assertEqual(c.screenRequest.blocked, c.screenRestrictions["phone"])
        with patch.object(c, "command") as command:
            c.cast.start("", False)
            c.cast.start("", True)
            c.keyMouse.start()
            c.share.start(1)
            c.share.start(2)
            command.assert_not_called()
            self.assertFalse(c.keyMouse.running)
            self.assertFalse(c.share.pending)
        c.update(c.connectionChanged, transport="usb", peer="127.0.0.1")
        self.assertFalse(c.screenRestrictions["phone"])
        self.assertTrue(c.screenRestrictions["game"])
        c.update(c.connectionChanged, transport="lan", devices=[dict(name="手机", connected=True)])
        self.assertFalse(any(c.screenRestrictions.values()))

    def _screen_command(self, token, verb):
        with self.listener.accept()[0] as connection:
            command = connection.recv(4096).decode().strip()
        prefix = f"peer 020304050607 screen_request {token} {verb} "
        self.assertTrue(command.startswith(prefix), command)
        payload = json.loads(command[len(prefix):])
        self.assertEqual(payload["selection"], 12)
        return payload

    def test_screen_requests_require_a_current_unexpired_foreground_offer(self):
        from screen_request import offer, SNAPSHOT
        c = self.controller
        state, item = self._screen_offer("phone")
        now = item["expires"] - 20000
        for change in (dict(mode="other"), dict(mode=[]), dict(device="bad"), dict(selection=True),
                       dict(selection=13), dict(token="b" * 31), dict(expires=now + 30001),
                       dict(expires=now), dict(token="a" * 31 + "\n")):
            self.assertFalse(offer(state, item | change, c._active_device, 12, now))
        for change in (dict(device_id="bad"), dict(selection=3), dict(screen_request_api=True), dict(connected=False)):
            self.assertFalse(offer(state | change, item, c._active_device, 12, now))
        self.assertFalse(c.screenRequest.answer(item["token"], True, True, True))
        (self.paths.runtime / SNAPSHOT).write_text(json.dumps(item | dict(mode="keyboard")))
        self.assertFalse(c.screenRequest.answer(item["token"], True, False, False))
        self.assertFalse(c.keyMouse.running)
        (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state | dict(selection=15)))
        self.assertFalse(c.screenRequest.answer(item["token"], True, False, False))
        self.assertFalse(c.screenRequest.token)
        with self.assertRaises(TimeoutError):
            self.listener.accept()

    def test_screen_offers_do_not_interrupt_a_session_or_inherit_desktop_grants(self):
        c = self.controller
        state, item = self._screen_offer("extend")
        c.share._once[1] = dict(primary=True, audio=True, control=True)
        c.data["castActive"] = True
        self.assertFalse(c.screenRequest.answer(item["token"], True, False, False))
        c.data["castActive"] = False
        self.assertTrue(c.screenRequest.answer(item["token"], True, False, False))
        payload = self._screen_command(item["token"], "expand start")
        self.assertEqual(payload["mode"], 1)
        for k in ("primary", "audio", "control"):
            self.assertIs(payload[k], False)
        c.screenRequest.sync(state)
        self.assertFalse(c.screenRequest.token)
        self.assertFalse(c.screenRequest.answer(item["token"], True, False, False))

    def test_screen_offers_cast_correct_modes_without_reusing_adb_audio(self):
        c = self.controller
        for i, mode in enumerate(("phone", "game")):
            state, item = self._screen_offer(mode, str(i) * 32)
            c.cast._adb_both = True
            c.data["audioMode"] = "both"
            self.assertTrue(c.screenRequest.answer(item["token"], True, False, False))
            payload = self._screen_command(item["token"], "cast")
            self.assertEqual((payload["cid"], payload["app"], payload["game"], payload["adb_both"]),
                             (0, "", mode == "game", False))
            c.cast.clear()

    def test_screen_request_keyboard_requires_consent_and_can_be_declined(self):
        c = self.controller
        state, item = self._screen_offer("keyboard")
        self.assertFalse(c.keyMouse.running)
        self.assertTrue(c.screenRequest.answer(item["token"], False, False, False))
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024).decode().strip(), f"peer 020304050607 screen_request {item['token']} dismiss")
        self.assertFalse(c.keyMouse.running)
        state, item = self._screen_offer("keyboard", "c" * 32)
        self.assertTrue(c.screenRequest.answer(item["token"], True, False, False))
        self.assertTrue(c.keyMouse.running)
        self.assertIn("side", self._screen_command(item["token"], "kms"))
        c.keyMouse.stop()

    def test_handoff_consent_cannot_be_replayed_or_retargeted(self):
        import time
        from phone_handoff import rows, SNAPSHOT
        c = self.controller
        c.data.update(connected=True, multiDevice=True)
        c._active_device, c._selection = "aa", 6
        state = dict(connected=True, device_id="AA", multi_device=True, selection=6, handoff_api=1)
        session = self.paths.runtime / "oplus-connectd-state.json"
        session.write_text(json.dumps(state))
        web = dict(kind="web", package="org.example.browser", title="https://example.org", until=int(time.time()) + 80,
                   selection=6, id="a"*32)
        snap = self.paths.runtime / SNAPSHOT
        snap.write_text(json.dumps([web]))
        c.handoff.sync(state)
        self.assertFalse(c.handoff.items)
        c.setAppRelay(True)
        self.assertEqual(c.handoff.items, [{k: v for k, v in web.items() if k != "selection"}])
        self.assertTrue(json.loads((self.paths.config / "config.json").read_text())["AppRelay"])
        for bad in [dict(title="https://user@example.org"), dict(until=1), dict(title="https://abc.def/path?token="),
                    dict(kind="wifi"), dict(id="x"), dict(kind="sms"), dict(package="bad\nname")]:
            self.assertFalse(rows([web | bad], 6))
        self.assertFalse(c.handoff.act(web["id"], "join"))
        session.write_text(json.dumps(state | dict(phone_switches={"handoff": False})))
        self.assertFalse(c.handoff.act(web["id"], "open"))
        self.assertFalse(c.handoff.items)
        session.write_text(json.dumps(state))
        c.handoff.sync(state)
        snap.write_text(json.dumps([web | dict(title="https://new.example.org")]))
        self.assertFalse(c.handoff.act(web["id"], "open"))
        session.write_text(json.dumps(state | dict(selection=7)))
        self.assertFalse(c.handoff.act(web["id"], "open"))
        session.write_text(json.dumps(state))
        c.handoff.sync(state)
        self.assertTrue(c.handoff.act(web["id"], "open"))
        c.handoff.sync(state)
        self.assertFalse(c.handoff.items)
        self.assertFalse(c.handoff.act(web["id"], "open"))
        with self.listener.accept()[0] as sock:
            self.assertEqual(sock.recv(4096).decode().strip(), f"peer aa handoff {web['id']} open")
        with self.assertRaises(TimeoutError):
            self.listener.accept()
        c.setAppRelay(False)
        self.assertFalse(c.handoff.items)

    def test_sharing_lock_blocks_actions_before_poll_and_retires_previous_tokens(self):
        import fcntl
        from phone_notifications import rows
        from notice_privacy import sharing
        c = self.controller
        state = dict(connected=True, device_id="AA", multi_device=True, selection=6, notification_api=2)
        c.data.update(connected=True, multiDevice=True)
        c._active_device, c._selection = "aa", 6
        self.assertTrue(c.hideWhileSharing)
        entry = dict(kind="common", app="测试", token="e"*32, selection=6, body="通知", reply=True)
        old = rows([entry], state, True, False)
        new = rows([entry | dict(token="d"*32)], state, True, False)
        c.update(c.notificationsChanged, notifications=old)
        self.assertIsNotNone(c._notice_privacy.fd)
        lock = self.paths.runtime / "screen-sharing.lock"
        with lock.open("w") as a, lock.open("r") as b:
            fcntl.flock(a, fcntl.LOCK_SH)
            fcntl.flock(b, fcntl.LOCK_SH)
            self.assertTrue(sharing(self.paths.runtime))
            self.assertFalse(c.notificationAction(entry["token"], "reply", "ignored"))
            self.assertTrue(c.noticesPaused)
            self.assertFalse(c.notifications)
            fcntl.flock(a, fcntl.LOCK_UN)
            self.assertFalse(c._notice_privacy.filter(old))
        self.assertFalse(sharing(self.paths.runtime))
        self.assertFalse(c._notice_privacy.filter([]))
        self.assertEqual(c._notice_privacy.filter(old + new), new)
        self.assertFalse(c.noticesPaused)
        with self.assertRaises(socket.timeout):
            self.listener.accept()

    def test_sharing_policy_save_failure_and_shutdown_release_the_display_guard(self):
        c = self.controller
        messages = []
        c.toast.connect(messages.append)
        with patch.object(c, "save_preferences", side_effect=OSError):
            c.setHideWhileSharing(False)
        self.assertTrue(c.hideWhileSharing)
        self.assertIn("保存失败", messages[-1])
        c.update(c.notificationsChanged, notifications=[dict(token="a"*32)])
        self.assertIsNotNone(c._notice_privacy.fd)
        c._notice_privacy.shutdown()
        c.update(c.notificationsChanged, notifications=[dict(token="b"*32)])
        self.assertIsNone(c._notice_privacy.fd)
        self.assertFalse(c._notice_privacy.timer.isActive())

    def test_only_desktop_sharing_hides_notices_and_preference_survives_other_changes(self):
        c = self.controller
        c.update(c.remoteChanged, remoteActive=True, remoteFileOnly=True)
        c.update(c.screenChanged, castActive=True, expandActive=False)
        self.assertFalse(c.noticesPaused)
        c.update(c.remoteChanged, remoteFileOnly=False)
        self.assertTrue(c.noticesPaused)
        c.setHideWhileSharing(False)
        self.assertFalse(c.noticesPaused)
        c.update(c.screenChanged, expandActive=True)
        c.setPreferences(True, True, False)
        self.assertFalse(c.noticesPaused)
        settings = json.loads((self.paths.config/"config.json").read_text())
        self.assertIs(settings["castScreenSettingMap"]["linux"]["hideNotificationsWhileSharing"],False)
        c.setHideWhileSharing(True)
        c.update(c.remoteChanged, remoteActive=False)
        self.assertTrue(c.noticesPaused)
        c.update(c.screenChanged, expandActive=False)
        self.assertFalse(c.noticesPaused)
        with self.assertRaises(socket.timeout):
            self.listener.accept()

    def test_notification_commands_require_an_exact_active_row_and_target(self):
        c = self.controller
        c.data.update(connected=True, multiDevice=True)
        c._active_device, c._selection = "aa", 6
        state = dict(connected=True, device_id="AA", multi_device=True, selection=6, notification_api=2)
        (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
        entry = dict(kind="common", app="示例", token="f" * 32, selection=6, body="测试通知",
                     key="hidden", buttons=[], reply=True, actions=[dict(id="0", label="查看")])
        folder = self.paths.runtime / "oplus-connectd-notifs.json"
        folder.write_text(json.dumps([entry]))
        from phone_notifications import rows
        c.data["notifications"] = rows([entry], state, True, False)
        self.assertNotIn("hidden", c.notifications[0].values())
        for token, op, arg in [("a"*32, "reply", "no"), (entry["token"], "button", "42"),
                               (entry["token"], "reply", "bad\nsecond line"), (entry["token"], "copy", "")]:
            self.assertFalse(c.notificationAction(token, op, arg))
        folder.write_text(json.dumps([entry | dict(selection=7)]))
        self.assertFalse(c.notificationAction(entry["token"], "reply", "changed"))
        folder.write_text(json.dumps([entry]))
        self.assertTrue(c.notificationAction(entry["token"], "reply", "好的"))
        self.assertFalse(c.notificationAction(entry["token"], "reply", "重复"))
        with self.listener.accept()[0] as sock:
            command = sock.recv(4096).decode()
            self.assertTrue(command.startswith("peer aa notice "))
            self.assertEqual(json.loads(command.removeprefix("peer aa notice ")),
                             dict(token=entry["token"], selection=6, op="reply", value="好的"))
        with self.assertRaises(TimeoutError):
            self.listener.accept()

    def test_remote_notification_revocation_blocks_current_rows_and_queued_actions(self):
        from phone_notifications import prepare, rows, SNAPSHOT
        state = dict(connected=True, device_id="020304050607", multi_device=True,
                     selection=1, notification_api=2, sync_request_api=1)
        c = self.controller
        c.data.update(connected=True, multiDevice=True)
        c._active_device, c._selection = state["device_id"], 1
        entry = dict(kind="call", app="演示", token="a"*32, selection=1, decline=True)
        (self.paths.runtime / SNAPSHOT).write_text(json.dumps([entry]))
        current = rows([entry], state, True, False)
        self.assertTrue(current[0]["decline"])
        self.assertFalse(rows([entry | dict(selection=True)], state, True, False))
        for changes in (dict(phone_switches={"notifications": False}),
                        dict(phone_switches={"interactive": False, "notifications": True}),
                        dict(phone_switches={"notifications": "false"}), dict(selection=True)):
            off = state | changes
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(off))
            self.assertFalse(rows([entry], off, True, False))
            self.assertIsNone(prepare(self.paths, state["device_id"], 1, current, entry["token"], "decline", "", False))
        c.phoneSync.sync(state | dict(phone_switches=dict(notifications=False, interactive=False)))
        self.assertNotIn("notifications", c.phoneSync.available)

    def test_notification_compatibility_never_exposes_code_or_stale_buttons(self):
        from phone_notifications import rows
        state = dict(connected=True, device_id="AA", selection=1, notification_api=2)
        code = dict(kind="code", key="otp:123456", title="123456", body="secret", token="f"*32,
                    selection=1, app="手机验证码", copy=True, reply=True)
        call = dict(kind="call", selection=1, token="b"*32, templates=[None, "later"], decline=True)
        data = rows([code, call, None, call | dict(selection=2)], state, True, False)
        self.assertEqual(len(data), 2)
        self.assertNotIn("123456", repr(data))
        self.assertNotIn("secret", repr(data))
        self.assertTrue(data[0]["copy"])
        self.assertFalse(data[0]["reply"] or data[1]["templates"])
        self.assertFalse(rows([code], state, True, True)[0]["copy"])
        self.assertFalse(rows([code], state, False, False))
        self.assertFalse(rows([code], state | dict(notification_api=1), True, False)[0]["copy"])

    def test_device_model_uses_names_and_status_only_and_targets_the_selected_device(self):
        store = {"devices": {"AA": {"device_name": "手机", "last_ip": "192.0.2.1"},
                             "BB": {"device_name": "平板", "last_ip": "192.0.2.2"}}}
        path = self.paths.config / "paired_devices.json"
        path.write_text(json.dumps(store))
        model = self.controller._device_list(True, "bb")
        self.assertEqual(model["devices"], [{"name": "平板", "connected": True},
                                           {"name": "手机", "connected": False}])
        self.controller._device_list(False, "")
        self.controller.connectDevice(1)
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"connect BB\n")
        del store["devices"]["AA"]
        path.write_text(json.dumps(store))
        self.assertEqual(self.controller._device_list(True, "")["devices"], [{"name": "平板", "connected": True}])
        path.write_text('{"devices":null}')
        self.assertFalse(self.controller._device_list(False, "")["hasPaired"])

    def test_device_kind_comes_from_confirmed_metadata_and_preserves_private_fields(self):
        path = self.paths.config / "paired_devices.json"
        path.write_text(json.dumps({"devices": {"AB": {"device_type": 10, "ksc_hex": "private"}}}))
        off = self.controller._device_list(False, "")
        self.assertEqual(off["devices"], [{"name": "平板", "connected": False, "tablet": True}])
        active = self.controller._device_list(True, "cd", {"cd": {"device_type": 10, "device_name": "设备 A"}})
        self.assertEqual(active["devices"][0], {"name": "设备 A", "connected": True, "tablet": True})
        self.assertNotIn("private", str(active))

    def test_dual_phones_switch_and_confirm_by_identity_after_reordering(self):
        c = self.controller
        c.attach = True
        a, b, d = "0A1122334455", "0B1122334455", "0C1122334455"
        (self.paths.config / "paired_devices.json").write_text(json.dumps({"devices": {
            key: {"device_name": label} for key, label in [(a, "平板"), (b, "手机"), (d, "旧手机")]}}))
        self.enterContext(patch.object(NativePaths, "backend_available", return_value=True))
        self.enterContext(patch.object(c, "refreshRemoteStatus"))
        self.enterContext(patch.object(c, "_sync_account_state"))
        def publish(first, second):
            peers = [dict(device_id=i, file_ready=True, transfer_api=1) for i in (first, second)]
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(
                dict(**peers[0], connected=True, multi_device=True, devices=peers)))
            c.poll()

        def expect(line):
            with self.listener.accept()[0] as connection:
                self.assertEqual(connection.recv(1024).decode().strip(), line)

        publish(a, b)
        self.assertEqual(c.onlineCount, 2)
        self.assertEqual(c.devices[0], {"name": "平板", "connected": True})
        self.assertTrue(c.peer_file_ready(b.casefold()))
        self.assertTrue(c.prepareDeviceAction(1, "disconnect"))
        c.connectDevice(1)
        expect(f"peer {a.lower()} select {b}")
        c.workspace.buffer = ("copy", [], a.lower())
        publish(b, a)
        self.assertIsNone(c.workspace.buffer)
        self.assertEqual(c.deviceName, "手机")
        c.confirmDeviceAction()
        expect(f"peer {b} disconnect")
        c.confirmDeviceAction()
        self.assertFalse(c.prepareDeviceAction(1, "forget"))
        self.assertTrue(c.prepareDeviceAction(2, "forget"))
        c.confirmDeviceAction()
        expect(f"forget {d}")
        c.data["expandActive"] = True
        c.connectDevice(1)
        with self.assertRaises(TimeoutError):
            self.listener.accept()

    def test_first_time_usb_and_explicit_device_selection(self):
        c = self.controller
        c.data.update(multiDevice=True, hasPaired=False)
        c.connectUsb()
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"connect usb\n")
        path = self.paths.runtime / "oplus-connectd-connection.json"
        path.write_text(json.dumps(dict(seq="1", status="usb_choose", usb=[
            dict(serial="1234567890", model="Phone"), dict(serial="abcdefghij", model="Pad")])))
        c._connection_result(True)
        self.assertEqual(c.usbChoices, ["Phone · 7890", "Pad · ghij"])
        c.chooseUsb(1)
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"connect usb abcdefghij\n")
        path.write_text(json.dumps(dict(seq="2", status="usb_authorize")))
        c._connection_result(True)
        self.assertFalse(c.usbChoices)
        self.assertIn("USB 调试", c.connectionHint)

    def test_usb_still_waits_for_phone_confirmation_when_logged_in(self):
        c = self.controller
        c.data.update(multiDevice=True, accountLoggedIn=True, autoConnect=True, hasPaired=True)
        path = self.paths.runtime / "oplus-connectd-connection.json"
        c.connectUsb()
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"connect usb\n")
        path.write_text(json.dumps(dict(seq="1", status="usb_confirm")))
        c._connection_result(True)
        self.assertTrue(c.connecting)
        self.assertIn("手机上确认", c.connectionHint)
        c.connectUsb()
        path.write_text(json.dumps(dict(seq="2", status="usb_failed")))
        c._connection_result(True)
        self.assertFalse(c.connecting)
        self.assertIn("USB 连接失败", c.connectionHint)
        with self.assertRaises(TimeoutError):
            self.listener.accept()
        c.connectUsb()
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"connect usb\n")

    def test_device_change_and_disconnect_invalidate_files_and_edit_watches(self):
        controller = self.controller
        controller.attach = True
        (self.paths.runtime / "oplus-connectd-capabilities.json").write_text('{"file_ready":true}')
        state = self.paths.runtime / "oplus-connectd-state.json"
        local = self.paths.runtime / "draft.txt"
        local.write_text("sample")
        with patch.object(NativePaths, "backend_available", return_value=True), patch.object(controller, "refreshRemoteStatus"):
            state.write_text('{"connected":true,"device_id":"A"}')
            controller.poll()
            for next_state in ({"connected": True, "device_id": "B"}, {"connected": False}):
                controller.data.update(files=[{"path": "/draft.txt"}], remotePath="/draft", loading=True)
                controller.requests["old"] = ("/draft", 1)
                controller.pending_edits["/other"] = {"name": "other"}
                controller.watch_local_edit(local, "/draft.txt")
                state.write_text(json.dumps(next_state))
                controller.poll()
                self.assertFalse(controller.files or controller.loading or controller.requests)
                self.assertFalse(controller.pending_edits or controller.watchedEditCount)
                self.assertEqual(controller.remotePath, PHONE_ROOT)

    def test_album_navigation_and_stale_results(self):
        controller = self.controller
        controller.data.update(connected=True, fileReady=True)
        controller.openFiles()
        self.assertEqual((controller.fileCategory, controller.fileSort), (2048, 9))
        controller.requests["stale"] = (PHONE_ROOT, 1)
        controller.selectCategory(1)
        self.assertFalse(controller.requests)
        controller.data.update(files=[{"name": "相册", "is_dir": True, "bucket": "camera"}])
        controller.openEntry(0)
        self.assertEqual((controller.albumName, controller._album_key), ("相册", "camera"))
        controller.parentDirectory()
        self.assertEqual((controller.fileCategory, controller.albumName), (1, ""))
        for path in ("relative", "/a/../b", "/a\nb"):
            controller.goPath(path)
            self.assertEqual(controller.fileCategory, 1)
        controller.goPath(PHONE_ROOT + "/Download")
        self.assertEqual(controller.fileCategory, 0)
        controller.parentDirectory()
        self.assertEqual(controller.remotePath, PHONE_ROOT)

    def test_transfer_history_records_only_submitted_requests_and_no_full_paths(self):
        controller = self.controller
        paths = ["/Download/中文 文件.txt", "/Download/notes.pdf"]
        controller.data.update(connected=True, fileReady=True, files=[{"path": p} for p in paths])
        controller.downloadFiles([1, -1, 0, 99])
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024).decode().strip(), file_command("get", paths[::-1]))
        source = self.paths.runtime / "upload.txt"
        source.write_text("sample")
        controller.upload([QUrl.fromLocalFile(str(source))])
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024).decode().strip(), file_command("put", [str(source)]))
        with patch.object(controller, "command", return_value=False):
            controller.downloadFiles([0])
        self.assertEqual([(t["action"], t["name"]) for t in controller.transfers],
                         [("导入", "upload.txt"), ("下载", "notes.pdf"), ("下载", "中文 文件.txt")])
        self.assertNotIn("/", str(controller.transfers))

    def test_tray_and_directory_requests_can_finish_out_of_order(self):
        controller = self.controller
        path = self.paths.runtime / "oplus-connectd-oshare.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(1)
            controller.oshare.connectToServer(str(path))
            self.assertTrue(controller.oshare.waitForConnected(1000))
            controller.data.update(connected=True, fileReady=True)
            with listener.accept()[0] as connection, connection.makefile("rb") as reader:
                connection.settimeout(1)
                controller.goPath(PHONE_ROOT + "/Documents")
                controller.refreshRecent()
                controller.oshare.flush()
                main, mini = json.loads(reader.readline()), json.loads(reader.readline())
                self.assertEqual(main["api"], "file.path.list")
                self.assertEqual(mini["body"]["categoryId"], 2049)
                self.assertEqual(mini["body"]["pageSize"], 3)
                for request, filename in ((mini, "photo.jpg"), (main, "notes.txt")):
                    message = {"sessionId": request["sessionId"], "result": [{"fileName": filename}]}
                    connection.sendall((json.dumps(message) + "\n").encode())
                    self.assertTrue(controller.oshare.waitForReadyRead(1000))
                    if request is mini:
                        self.assertTrue(controller.loading)
                        self.assertEqual(controller.files, [])
                self.assertEqual(controller.recentFiles[0]["name"], "photo.jpg")
                self.assertEqual(controller.files[0]["name"], "notes.txt")
                self.assertEqual(controller.remotePath, PHONE_ROOT + "/Documents")
                controller.downloadRecent(0)
                with self.listener.accept()[0] as client:
                    self.assertEqual(client.recv(1024).decode().strip(), "get " + PHONE_ROOT + "/photo.jpg")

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

    def test_file_reminder_toggle_updates_all_connections_without_clobbering_other_settings(self):
        self.controller.data.update(connected=True, multiDevice=True)
        path = self.paths.config / "config.json"
        path.write_text(json.dumps({"unrelated": {"value": 7}, "castScreenSettingMap": {"linux": {"mode": 1}}}))
        self.controller.setFileReminders(False)
        with self.listener.accept()[0] as connection:
            self.assertEqual(connection.recv(1024), b"push_ability\n")
        self.paths.save_preferences(clipboard=True, notifications=False)
        data = json.loads(path.read_text())
        self.assertFalse(data["Newfilereminder"])
        self.assertEqual(data["unrelated"], {"value": 7})
        self.assertEqual(data["castScreenSettingMap"]["linux"]["mode"], 1)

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

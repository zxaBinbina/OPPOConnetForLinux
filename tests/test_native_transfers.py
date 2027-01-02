import json
import base64
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import socket
import unittest
from unittest.mock import patch

from PySide6.QtCore import QMimeData, QObject, QUrl, Signal
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths, PHONE_ROOT
from native_controller import NativeController
from transfer_queue import TransferQueue
from phone_thumbnails import safe_image
from quick_client import enqueue_selections, send_files


class FileClipboard(QObject):
    dataChanged = Signal()

    def __init__(self, *paths):
        super().__init__()
        self.mime = QMimeData()
        self.mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])

    def mimeData(self):
        return self.mime


class QueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["native-tests", "-platform", "offscreen"])

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="qt-jobs-")))
        self.paths = NativePaths(*(root / k for k in ("config", "run", "dl", "bin", "log")))
        self.paths.prepare()
        self.paths.downloads.mkdir()
        self.state = self.paths.runtime / "oplus-connectd-state.json"
        self.state.write_text('{"device_id":"AA","connected":true}')
        with patch("native_controller.detect_interfaces", return_value=[]):
            self.c = NativeController(self.paths, attach=True)
        self.addCleanup(self.c.shutdown)
        self.c.timer.stop()
        self.c._active_device = "aa"
        self.c._ready_peers = {"aa"}
        self.c._tracked = True
        self.c.data.update(connected=True, fileReady=True, files=[
            dict(name=n, path=PHONE_ROOT + "/" + n, is_dir=False) for n in ("报告.txt", "sample.png")])
        self.command = self.enterContext(patch.object(self.c, "command", return_value=True))
        self.queue = self.c.transfer_queue

    def status(self, job, state, size=0, **more):
        ident = job["id"]
        message = {"id": ident, "device": "AA", "state": state, "bytes": size, "total": 30, **more}
        (self.paths.runtime / f"transfer-{ident}.json").write_text(json.dumps(message))
        self.queue.tick()

    def paste_clipboard(self, *files):
        self.c._selection = 5
        self.c.data.update(multiDevice=True, managementReady=True, remotePath=PHONE_ROOT + "/Documents")
        self.state.write_text(json.dumps(dict(connected=True, device_id="AA", selection=5, multi_device=True,
                                              file_ready=True, transfer_api=1, paste_guard_api=1)))
        clipboard = FileClipboard(*files)
        self.enterContext(patch("phone_paste.QGuiApplication.clipboard", return_value=clipboard))
        return self.c.phonePaste, clipboard

    def test_paste_gnome_cut_keeps_empty_folder_and_local_file_after_success(self):
        folder = self.paths.downloads / "新文件夹"
        folder.mkdir()
        source = self.paths.downloads / "文件 #.txt"
        source.touch()
        paste, clipboard = self.paste_clipboard()
        clipboard.mime.setData("x-special/gnome-copied-files", b"cut\r\n" + b"\r\n".join(
            bytes(QUrl.fromLocalFile(str(p)).toEncoded()) for p in (folder, source)))
        paste.prepare()
        self.assertEqual([item["name"] for item in paste.entries], [folder.name, source.name])
        self.assertEqual(paste.target, self.c.remotePath)
        self.command.assert_not_called()
        paste.send()
        paste.send()
        self.assertFalse(paste.active)
        second, first = self.queue.jobs
        for j, file in ((first, folder), (second, source)):
            request = json.loads(self.command.call_args.args[0].removeprefix("transfer "))
            self.assertEqual(request["target"], self.c.remotePath)
            self.assertEqual(request["path"], str(file))
            guard = request["source_guard"]
            self.assertEqual((guard["ino"], guard["selection"], guard["upload_folder"]),
                             (file.stat().st_ino, 5, file.is_dir()))
            self.status(j, "done")
            self.assertTrue(file.exists())
        self.assertFalse(self.queue._reviewed)
        self.assertNotIn("source_guard", self.queue.path.read_text())
        self.assertNotIn("ino", self.queue.path.read_text())

    def test_paste_invalidates_clipboard_review_before_submission(self):
        file = self.paths.downloads / "a"
        file.touch()
        paste, clipboard = self.paste_clipboard(file)
        for invalidate in (clipboard.dataChanged.emit,
                           lambda: self.c.update(self.c.filesChanged, fileRevision=self.c.fileRevision + 1),
                           lambda: self.c.update(self.c.filesChanged, remotePath=PHONE_ROOT),
                           lambda: self.c.update(self.c.fileActionsChanged, fileBusy=True)):
            self.c.data.update(fileBusy=False, remotePath=PHONE_ROOT + "/Documents")
            paste.prepare()
            self.assertTrue(paste.active)
            invalidate()
            self.assertFalse(paste.active)
            paste.send()
        self.c.data["fileBusy"] = False
        paste.prepare()
        with patch("phone_paste.time.monotonic", return_value=paste._expires):
            paste.send()
        paste.prepare()
        file.unlink()
        file.touch()
        paste.send()
        paste.prepare()
        file.unlink()
        paste.send()
        file.touch()
        paste.prepare()
        clipboard.mime.setUrls([QUrl("https://example.invalid/file")])
        paste.send()
        self.assertFalse(paste.active)
        self.command.assert_not_called()
        self.assertFalse(self.queue.jobs)

    def test_paste_rejects_link_private_source_duplicates_and_non_local_urls(self):
        source = self.paths.downloads / "test"
        source.touch()
        link = source.with_suffix(".ln")
        link.symlink_to(source)
        paste, clipboard = self.paste_clipboard()
        url = QUrl.fromLocalFile(str(source))
        for urls in ([url, url], [url, QUrl.fromLocalFile(str(source.parent))], [url] * 201,
                     [url, QUrl.fromLocalFile(str(link))], [QUrl("file://host/root/a")],
                     [QUrl("https://example.invalid/")], [QUrl.fromLocalFile(str(self.paths.runtime))],
                     [QUrl.fromLocalFile(str(self.paths.config.parent))], [QUrl("file:///")]):
            clipboard.mime.setUrls(urls)
            paste.prepare()
            self.assertFalse(paste.active)
        clipboard.mime.setUrls([url])
        clipboard.mime.setData("x-kde-passwordManagerHint", b"secret")
        paste.prepare()
        self.assertFalse(paste.active)
        clipboard.mime.removeFormat("x-kde-passwordManagerHint")
        state = json.loads(self.state.read_text())
        for wrong in (None, [], state | {"paste_guard_api": True}, state | {"multi_device": False},
                      state | {"selection": 6}, state | {"device_id": "B"}):
            self.state.write_text(json.dumps(wrong))
            paste.prepare()
            self.assertFalse(paste.active)
        self.command.assert_not_called()

    def test_paste_rechecks_queued_files_and_does_not_replay_on_restart(self):
        a, b = [self.paths.downloads / n for n in ("a", "b")]
        a.touch()
        b.touch()
        paste, _ = self.paste_clipboard(a, b)
        paste.prepare()
        paste.send()
        second, first = self.queue.jobs
        self.assertEqual(second["state"], "queued")
        reloaded = TransferQueue(self.c)
        reloaded.tick()
        with self.assertRaisesRegex(ValueError, "重新粘贴"):
            reloaded.act(second["id"], "retry")
        b.write_text("new")
        self.status(first, "done")
        self.assertEqual(second["state"], "interrupted")
        self.assertFalse(self.c.transfers[0]["retry"])
        self.assertFalse(self.queue._reviewed)
        self.command.assert_called_once()
        paste.prepare()
        paste.send()
        self.c._selection = 6
        self.queue.tick()
        self.assertEqual(self.queue.jobs[0]["state"], "interrupted")
        self.assertEqual(self.command.call_count, 2)

    def albums(self):
        from native_backend import normalize_file_response
        state = dict(device_id="AA", connected=True, file_ready=True, transfer_api=1,
                     album_download_api=1, selection=3, multi_device=True)
        self.state.write_text(json.dumps(state))
        self.c._selection = 3
        self.c._album_peers = {"aa"}
        self.c.data.update(multiDevice=True, albumDownloadReady=True, managementReady=True, fileCategory=1)
        source = [dict(bucketName=name, count=i+3, key=key+"/", coverPath=PHONE_ROOT+"/"+key+"/cover.jpg")
                  for i,(name,key) in enumerate([("相机","DCIM/Camera"), ("截图","Pictures/Screenshots")])]
        entries = normalize_file_response({"result": {"data": {"result": source}}}, PHONE_ROOT)
        self.c.describe_files(entries)
        self.c.data["files"] = entries
        return state, entries

    def test_album_jobs_do_not_fall_back_to_copying_the_directory_or_cover(self):
        from desktop_files import local_copy
        state, entries = self.albums()
        c = self.c
        self.assertEqual(entries[0]["sizeLabel"], "3 张")
        c.downloadFiles([0, 0])
        c.downloadFiles([0, -1])
        self.command.assert_not_called()
        c.downloadFiles([0,1])
        second, first = self.queue.jobs
        req = json.loads(self.command.call_args.args[0].removeprefix("transfer "))
        self.assertEqual(req, dict(id=first["id"], device="aa", op="get_album", folder=True,
                                   path=f"{PHONE_ROOT}/DCIM/Camera", target="DCIM/Camera/"))
        self.assertEqual(second["state"], "queued")
        saved = self.paths.downloads / "Camera (1)"
        saved.mkdir()
        (saved / "pic.jpg").write_bytes(b"photo")
        self.status(first, "done", 5, saved=saved.name)
        self.assertEqual(local_copy(self.queue, first), saved)
        self.assertEqual(second["state"], "waiting")
        self.assertEqual(json.loads(self.command.call_args.args[0][9:])["target"],"Pictures/Screenshots/")
        with patch.object(c.desktopFiles, "_send", return_value=True) as send:
            c.desktopFiles.selection(None,[0],c.fileRevision,"copy")
            send.assert_called_once_with(None,[saved],"copy")
            send.reset_mock()
            c.data.update(fileCategory=0,files=[dict(name="Camera",is_dir=True,path=first["path"])])
            c.desktopFiles.selection(None,[0],c.fileRevision,"copy")
            send.assert_not_called()
        self.status(second,"failed")
        with self.assertRaises(ValueError):
            self.queue.act(second["id"],"verify")
        self.queue.act(second["id"],"retry")
        self.assertEqual(json.loads(self.command.call_args.args[0][9:])["op"],"get_album")
        self.assertEqual(TransferQueue(c).jobs[0]["state"],"interrupted")
        self.assertFalse(self.queue.valid_record(first | dict(target="DCIM/Private/")))
        c._album_peers.clear()
        self.queue.disconnect_unavailable({"aa"},set(),set())
        self.assertEqual(self.queue.jobs[0]["state"],"interrupted")

    def test_album_download_requires_the_original_album_and_complete_service(self):
        state, entries = self.albums()
        c = self.c
        for bad in (dict(selection=4),dict(album_download_api=True),dict(file_ready=False),
                    dict(album_download_api=None),dict(device_id="BB")):
            self.state.write_text(json.dumps(state|bad))
            c.downloadFiles([0])
        self.state.write_text(json.dumps(state))
        for bad in (dict(albumRoot=""), dict(bucket="DCIM/Other"), dict(is_dir=False), dict(path=entries[0]["cover"])):
            c.data.update(files=[entries[0]|bad])
            c.downloadFiles([0])
        c.data.update(files=entries, fileReady=False, verifiedDownloadReady=True, verifiedFolderReady=True,
                      albumDownloadReady=False)
        c.downloadVerified(0, c.fileRevision)
        self.assertFalse(c.desktopFiles.selection(None,[0],c.fileRevision,"drag"))
        self.command.assert_not_called()
        self.assertFalse(self.queue.jobs)

    def test_album_thumbnail_uses_only_a_matching_cover(self):
        state, entries = self.albums()
        self.c.thumbnails.enabled=True
        self.c.fileThumbnail(0,self.c.fileRevision)
        req = json.loads(self.command.call_args.args[0].removeprefix("thumbnail "))
        self.assertEqual(req["path"],entries[0]["cover"])
        self.command.reset_mock()
        entries[1]["cover"]=""
        self.c.fileThumbnail(1,self.c.fileRevision)
        self.command.assert_not_called()

    def test_desktop_export_checks_origin_local_stamp_and_file_list_mime(self):
        from desktop_files import MARKER, mime_data
        self.c.data["managementReady"] = True
        files = self.c.desktopFiles
        saved = self.paths.downloads / "报告 #.txt"
        self.c.downloadFiles([0])
        saved.write_text("test")
        self.status(self.queue.jobs[0], "done", saved=saved.name)
        mime = mime_data([saved])
        self.assertTrue(mime.hasFormat(MARKER))
        self.assertEqual(mime.urls()[0].toLocalFile(), str(saved))
        self.assertIn(b"%23", bytes(mime.data("x-special/gnome-copied-files")))
        self.assertEqual(bytes(mime.data("application/x-kde-cutselection")), b"0")
        with patch.object(files, "_send", return_value=True) as send:
            files.selection(None, [0], self.c.fileRevision, "copy")
            send.assert_called_once_with(None, [saved], "copy")
            send.reset_mock()
            self.c.data["files"][0]["mtime"] = 1800000000.5
            self.assertFalse(files._copies("aa", self.c.files[:1])[0])
            self.c.data["files"][0].pop("mtime")
            self.c.data["files"][0]["modified"] = "later"
            files.selection(None, [0], self.c.fileRevision, "copy")
            self.c.data["files"][0]["modified"] = ""
            files.selection(None, [0], self.c.fileRevision + 1, "copy")
            files.selection(None, [0, 0], self.c.fileRevision, "copy")
            saved.unlink()
            saved.write_text("changed")
            files.selection(None, [0], self.c.fileRevision, "copy")
            files.saved(None, self.queue.jobs[0]["id"], "copy")
            saved.unlink()
            saved.symlink_to(self.state)
            files.saved(None, self.queue.jobs[0]["id"], "copy")
            send.assert_not_called()

    def test_drag_waits_for_matching_jobs_and_release_does_not_cancel_download(self):
        from PySide6.QtCore import Qt
        from unittest.mock import Mock
        self.c.data.update(managementReady=True)
        files, window = self.c.desktopFiles, Mock()
        with patch.object(files, "_send") as send, patch("desktop_files.QGuiApplication.mouseButtons", return_value=Qt.LeftButton):
            files.selection(window, [0, 1], self.c.fileRevision, "drag")
            self.assertTrue(files.preparing)
            files.release()
            self.assertFalse(files.preparing)
            self.assertEqual(len(self.queue.jobs), 2)
            files.selection(window, [0, 1], self.c.fileRevision, "drag")
            self.assertEqual(len(self.queue.jobs), 2)
            second, first = self.queue.jobs
            paths = []
            for j in (first, second):
                send.assert_not_called()
                paths.append(self.paths.downloads / j["name"])
                paths[-1].write_text("test")
                self.status(j, "done", saved=j["name"])
                files.tick()
            self.assertFalse(files.preparing)
            send.assert_called_once_with(window, paths, "drag")
            send.reset_mock()
            paths[0].unlink()
            files.selection(window, [0, 1], self.c.fileRevision, "drag")
            self.c._selection = 4
            files.tick()
            self.assertFalse(files.preparing)
            send.assert_not_called()

    def test_sequential_progress_cancel_retry_and_late_ack(self):
        self.c.downloadFiles([0, 1])
        self.assertEqual(self.command.call_count, 1)
        second, first = self.queue.jobs
        self.assertEqual((first["state"], second["state"]), ("waiting", "queued"))
        self.status(first, "running", 15)
        self.assertEqual(self.c.transfers[1]["progress"], .5)
        self.status(first, "done", 30, device="BB")
        self.assertEqual(first["state"], "running")
        self.queue.act(first["id"], "cancel")
        self.command.assert_called_with("cancel_transfer " + first["id"])
        self.status(first, "cancelled")
        self.assertEqual(second["state"], "waiting")
        self.status(first, "done", 30)
        self.assertEqual(first["state"], "cancelled")
        self.status(second, "failed")
        self.queue.act(first["id"], "retry")
        self.assertNotEqual(first["id"], self.queue.jobs[0]["id"])
        self.queue.act("", "clear")
        self.assertEqual(len(self.c.transfers), 1)

    def test_private_restart_without_replay_or_cross_device_retry(self):
        self.c.downloadFiles([0, 1])
        self.assertEqual(self.queue.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(PHONE_ROOT, repr(self.c.transfers))
        self.command.reset_mock()
        reloaded = TransferQueue(self.c)
        self.assertEqual({r["state"] for r in reloaded.jobs}, {"interrupted"})
        reloaded.tick()
        self.c._active_device = "bb"
        with self.assertRaises(ValueError):
            reloaded.act(reloaded.jobs[0]["id"], "retry")
        self.command.assert_not_called()

    def test_upload_waits_for_confirm_and_does_not_clear_running(self):
        src = self.paths.config / "test.txt"
        src.write_text("abc")
        self.c.uploadTo([QUrl.fromLocalFile(str(src))], PHONE_ROOT + "/Documents")
        cmd = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
        self.assertEqual((cmd["device"], cmd["target"]), ("aa", PHONE_ROOT + "/Documents"))
        job, = self.queue.jobs
        self.status(job, "confirming", 30)
        self.queue.act("", "clear")
        self.assertEqual(self.c.activeTransfers, 1)
        self.status(job, "done", 30)
        self.assertEqual(self.c.activeTransfers, 0)
        self.assertEqual(self.c.transfers[0]["state"], "done")

    def setup_push(self, transport="lan"):
        state = dict(device_id="AA", connected=True, selection=7, multi_device=True,
                     file_ready=False, management_ready=True, verified_download_api=2,
                     transport=transport, upload_api=1)
        self.enterContext(patch.object(NativePaths, "backend_available", return_value=True))
        self.state.write_text(json.dumps(state))
        self.c.poll()
        self.c.data.update(files=[dict(name="报告.txt", path=PHONE_ROOT + "/报告.txt", is_dir=False)])
        self.command.reset_mock()
        return state

    def test_independent_upload_double_checks_device_epoch_transport_and_capabilities(self):
        state = self.setup_push()
        c = self.c
        self.assertFalse(c._tracked or c.fileReady or c.thumbnails.enabled or c.peer_file_ready("aa"))
        self.assertTrue(c.uploadReady and c.peer_upload_ready("aa"))
        file = self.paths.config / "报告.txt"
        file.write_text("content")
        urls = [QUrl.fromLocalFile(str(file))]
        for change in (dict(upload_api=True), dict(upload_api=1.0), dict(upload_api=0), dict(transport="usb"),
                       dict(verified_download_api=1), dict(device_id="bb"), dict(selection=8),
                       dict(multi_device=False), dict(management_ready=False), dict(file_ready=True)):
            self.state.write_text(json.dumps(state | change))
            self.assertFalse(c.uploadTo(urls, ""))
        self.state.write_text(json.dumps(state))
        self.assertFalse(c.uploadTo(urls, PHONE_ROOT + "/Android/data"))
        self.assertFalse(c.uploadTo(urls, "/root"))
        c.downloadFiles([0])
        with self.assertRaises(ValueError):
            self.queue.add("下载", [PHONE_ROOT + "/报告.txt"])
        self.command.assert_not_called()
        self.assertTrue(c.beginDrop())
        self.assertTrue(c.finishDrop(urls, PHONE_ROOT))
        command = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
        self.assertEqual((command["op"],command["target"],command["device"]),("push",PHONE_ROOT,"aa"))
        self.assertNotIn("verify_adb", command)
        self.status(self.queue.jobs[0], "failed")
        self.queue.act(self.queue.jobs[0]["id"],"retry")
        self.assertEqual(self.command.call_count, 2)
        target = PHONE_ROOT + "/Documents"
        self.assertTrue(c.beginUpload(target))
        c.finishUpload(urls)
        self.assertEqual(self.queue.jobs[0]["target"],target)
        self.state.write_text(json.dumps(state | dict(upload_api=None)))
        c.poll()
        self.assertFalse(c.uploadReady)
        self.assertTrue(c.verifiedDownloadReady)
        self.assertEqual([j["state"] for j in self.queue.jobs[:2]],["interrupted"]*2)
        self.state.write_text(json.dumps(state))
        c.poll()
        self.assertEqual(self.command.call_count,2)

    def test_one_phone_can_continue_sending_after_another_initializes(self):
        state = self.setup_push("usb")
        selected = dict(device_id="BB", file_ready=True, transfer_api=1, transport="lan")
        self.queue.add("导入", [str(self.state),str(self.state)])
        second, first = self.queue.jobs
        self.state.write_text(json.dumps(dict(connected=True, multi_device=True, selection=8,
                                              devices=[selected,state], **selected)))
        self.c.poll()
        self.assertTrue(self.c.fileReady and self.c.uploadReady)
        self.assertFalse(self.c.peer_file_ready("aa"))
        self.assertTrue(self.c.peer_upload_ready("aa"))
        self.queue.add("导入",[str(self.state)])
        self.status(first,"done")
        operations = [json.loads(c.args[0].split(" ",1)[1]) for c in self.command.call_args_list]
        self.assertEqual([(o["op"],o["device"]) for o in operations],[("push","aa"),("put","bb"),("push","aa")])
        self.assertEqual(second["state"],"waiting")

    def test_confirmed_preview_and_writeback_do_not_reuse_adb_grant(self):
        self.setup_push()
        c = self.c
        path = self.paths.downloads / "报告 (2).txt"
        path.write_text("只预览")
        seen = []
        c.previewReady.connect(lambda *args: seen.append(args))
        for action in ("预览", "编辑"):
            c.receiveVerified(0,c.fileRevision + 1,action)
        c.receiveVerified(0,c.fileRevision,"回写")
        self.command.assert_not_called()
        c.receiveVerified(0,c.fileRevision,"预览")
        self.assertEqual(self.queue.jobs[0]["action"],"预览")
        self.status(self.queue.jobs[0],"done",saved=path.name)
        self.assertEqual(seen[0][-1],"只预览")
        self.assertFalse(c.watchedEditCount)
        c.receiveVerified(0,c.fileRevision,"编辑")
        job=self.queue.jobs[0]
        self.assertEqual(job["action"],"编辑")
        self.assertIn(job["path"],c.pending_edits)
        self.status(job,"unverified")
        self.assertFalse(c.pending_edits)
        with self.assertRaises(ValueError):
            self.queue.act(job["id"],"retry")
        self.queue.act(job["id"],"verify")
        with patch("native_controller.QDesktopServices.openUrl", return_value=True) as launch:
            self.status(self.queue.jobs[0],"done",saved=path.name)
            launch.assert_called_once_with(QUrl.fromLocalFile(str(path)))
        self.assertTrue(c.watchedEditCount)
        path.write_text("更新")
        c.check_edit_watches()
        commands = [json.loads(a.args[0].split(" ",1)[1]) for a in self.command.call_args_list]
        self.assertEqual([(q["op"], q.get("verify_adb")) for q in commands],
                         [("get", True)]*3 + [("push_edit", None)])
        self.assertEqual(commands[-1]["target"],job["path"])
        self.assertNotIn("verify_adb", self.queue.path.read_text())

    def test_one_shot_editor_rejects_unsupported_type_and_stale_actions(self):
        state = self.setup_push()
        c = self.c
        for key in ("目标.desktop", "文档.sh", "照片.apk"):
            for action in ("编辑", "预览"):
                with self.assertRaises(ValueError):
                    self.queue.add(action,[PHONE_ROOT + "/" + key],verify_adb=True)
        self.state.write_text(json.dumps(state | dict(upload_api=0)))
        c.receiveVerified(0,c.fileRevision,"编辑")
        self.command.assert_not_called()
        self.state.write_text(json.dumps(state))
        c.receiveVerified(0,c.fileRevision,"编辑")
        self.assertTrue(c.pending_edits)
        c.stopEditWatches()
        self.assertFalse(c.pending_edits)
        (self.paths.downloads / "报告.txt").write_text("旧副本")
        with patch("native_controller.QDesktopServices.openUrl") as launch:
            self.status(self.queue.jobs[0],"done",saved="报告.txt")
            launch.assert_not_called()
        self.assertFalse(c.watchedEditCount)

    def test_stream_fallback_requires_same_video_at_confirmation(self):
        state = self.setup_push() | dict(video_preview_api=1)
        self.state.write_text(json.dumps(state))
        video = self.c.phoneVideo
        video.sync(state)
        item = dict(name="测试.mp4",path=PHONE_ROOT+"/测试.mp4",size=5678)
        self.assertTrue(video.start(item))
        first = video.revision
        self.assertTrue(video.start(item))
        self.assertFalse(video.downloadVerified(first))
        self.assertFalse(self.queue.jobs)
        self.assertTrue(video.downloadVerified(video.revision))
        self.assertEqual(self.queue.jobs[0]["action"],"预览")
        self.assertIs(json.loads(self.command.call_args.args[0].split(" ",1)[1])["verify_adb"], True)

    def test_dolphin_independent_send_goes_through_selected_ui_queue_only(self):
        state=self.setup_push()
        source = self.paths.config / "文件夹"
        source.mkdir()
        with socket.socket(socket.AF_UNIX) as sock, ThreadPoolExecutor(1) as pool:
            sock.settimeout(3)
            sock.bind(str(self.paths.runtime / "ui.sock"))
            sock.listen()
            with patch.object(NativePaths, "connection_state", return_value=state):
                submitted = pool.submit(send_files, self.paths, [str(source)])
                client, _ = sock.accept()
                with client, client.makefile("rb") as stream:
                    request = json.loads(stream.readline())
                    self.assertEqual(request["selection"],7)
                    with self.assertRaises(ValueError):
                        enqueue_selections(self.c,request | dict(selection=9))
                    enqueue_selections(self.c,request)
                    client.sendall(b'{"ok":true}\n')
                submitted.result(timeout=3)
        cmd = json.loads(self.command.call_args.args[0].split(" ",1)[1])
        self.assertEqual((cmd["op"],cmd["path"]),("push",str(source)))

    def test_unverified_transfer_stops_and_waits_for_a_manual_retry(self):
        notices = []
        self.c.toast.connect(notices.append)
        self.c.download(0)
        job, = self.queue.jobs
        self.status(job, "unverified")
        self.assertIn("证书", self.c.transfers[0]["status"])
        self.assertIn("证书", notices[-1])
        self.assertTrue(self.c.transfers[0]["retry"])
        self.assertEqual(self.c.activeTransfers, 0)
        self.assertEqual(self.command.call_count, 1)
        self.c.transferAction(job["id"], "retry")
        self.assertEqual(self.command.call_count, 2)
        self.assertNotIn("verify_adb", self.command.call_args.args[0])

    def test_verified_single_download_requires_current_wireless_device_and_revision(self):
        c = self.c
        c._tracked = False
        c._ready_peers.clear()
        c._selection = 7
        c.data.update(fileReady=False, managementReady=True, multiDevice=True, transport="lan", verifiedDownloadReady=True)
        state = dict(device_id="AA", connected=True, transport="lan", selection=7, multi_device=True,
                     file_ready=False, management_ready=True, verified_download_api=1)
        for change in ({"device_id": "BB"}, {"selection": 8}, {"transport": "usb"},
                       {"management_ready": False}, {"verified_download_api": None}, {"verified_download_api": True}):
            self.state.write_text(json.dumps(state | change))
            c.downloadVerified(0, c.fileRevision)
        self.state.write_text(json.dumps(state))
        c.downloadVerified(0, c.fileRevision - 1)
        c.downloadFiles([0, 1])
        for change in ({"is_dir": True}, {"bucket": "album"}):
            saved = c.files[0]
            c.data["files"][0] = saved | change
            c.downloadVerified(0, c.fileRevision)
            c.data["files"][0] = saved
        self.command.assert_not_called()
        self.assertFalse(self.queue.jobs)
        c.downloadVerified(0, c.fileRevision)
        c.downloadVerified(1, c.fileRevision)
        self.command.assert_called_once()
        command = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
        self.assertEqual(command["path"], c.files[0]["path"])
        self.assertIs(command["verify_adb"], True)
        self.assertNotIn("verify_adb", self.queue.path.read_text())
        job = self.queue.jobs[0]
        self.status(job, "unverified")
        with self.assertRaises(ValueError):
            self.queue.act(job["id"], "retry")
        self.queue.act(job["id"], "verify")
        self.assertEqual(self.command.call_count, 2)
        self.assertFalse(c.fileReady)

    def test_version_two_binds_folder_and_checks_live_link_before_each_confirmation(self):
        c = self.c
        state = dict(device_id="AA", connected=True, selection=7, multi_device=True,
                     file_ready=False, management_ready=True, verified_download_api=2)
        self.enterContext(patch.object(NativePaths, "backend_available", return_value=True))
        path = PHONE_ROOT + "/假期"
        for transport in ("lan", "usb"):
            current = state | dict(transport=transport)
            self.state.write_text(json.dumps(current))
            c.poll()
            self.assertTrue(c.verifiedFolderReady and c.verifiedDownloadReady)
            self.assertFalse(c.fileReady or c._tracked)
            self.command.reset_mock()
            c.update(c.filesChanged, files=[dict(name="假期", is_dir=True, path=path)])
            for change in ({"verified_download_api": 1}, {"verified_download_api": 2.0}, {"device_id": "bb"},
                           {"selection": 8}, {"multi_device": False}, {"file_ready": True}, {"management_ready": False},
                           {"transport": "lan" if transport == "usb" else "usb"}):
                self.state.write_text(json.dumps(current | change))
                c.downloadVerified(0, c.fileRevision)
            self.state.write_text(json.dumps(current))
            with self.assertRaises(ValueError):
                self.queue.add("下载", [path, path + "/foo"], folders={path}, verify_adb=True)
            for invalid in (PHONE_ROOT, "/storage/emulated/0/Android/data/one", "/private/data", path + "/../bad"):
                with self.assertRaises(ValueError):
                    self.queue.add("下载", [invalid], folders={invalid}, verify_adb=True)
            c.data["fileCategory"] = 1001
            c.downloadVerified(0, c.fileRevision)
            c.data["fileCategory"] = 0
            self.command.assert_not_called()
            c.downloadVerified(0, c.fileRevision)
            self.command.assert_called_once()
            req = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
            self.assertEqual((req["device"], req["path"], req["op"]), ("aa", path, "get"))
            self.assertIs(req["folder"], True)
            self.assertIs(req["verify_adb"], True)
            self.assertTrue(c.transfers[0]["is_dir"])
            job = self.queue.jobs[0]
            self.status(job, "failed")
            self.state.write_text(json.dumps(current | {"verified_download_api": 1}))
            for action in ("retry", "verify"):
                with self.assertRaises(ValueError):
                    self.queue.act(job["id"], action)
            self.state.write_text(json.dumps(current))
            self.queue.act(job["id"], "verify")
            self.assertEqual(self.command.call_count, 2)
            self.assertIs(json.loads(self.command.call_args.args[0].split(" ", 1)[1])["folder"], True)
            self.assertNotIn("verify_adb", self.queue.path.read_text())
            self.status(self.queue.jobs[0], "done")
        self.state.write_text(json.dumps(state | {"transport": "usb", "verified_download_api": 1}))
        c.poll()
        self.assertFalse(c.verifiedFolderReady or c.verifiedDownloadReady)
        self.state.write_text(json.dumps(state | {"transport": "lan", "verified_download_api": 1}))
        c.poll()
        self.assertTrue(c.verifiedDownloadReady)
        self.assertFalse(c.verifiedFolderReady)

    def test_certificate_retry_is_device_bound_explicit_and_not_persisted(self):
        self.c.download(0)
        job, = self.queue.jobs
        self.status(job, "unverified")
        self.c._active_device = "bb"
        with self.assertRaisesRegex(ValueError, "原来的设备"):
            self.queue.act(job["id"], "verify")
        self.c._active_device = "aa"
        self.queue.act(job["id"], "verify")
        command = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
        self.assertIs(command.pop("verify_adb"), True)
        self.assertEqual((command["device"], command["op"], command["path"]), ("aa", "get", job["path"]))
        self.assertNotIn("verify_adb", self.queue.path.read_text())
        with self.assertRaisesRegex(ValueError, "传输结束"):
            self.queue.act(job["id"], "verify")
        self.status(self.queue.jobs[0], "interrupted")
        self.queue.act(self.queue.jobs[0]["id"], "retry")
        self.assertNotIn("verify_adb", self.command.call_args.args[0])

    def test_folder_request_keeps_folder_flag_on_retry_and_can_reveal_empty_copy(self):
        self.c.data["files"] = [dict(name="假期", path=PHONE_ROOT + "/假期", is_dir=True)]
        self.c.download(0)
        self.assertTrue(json.loads(self.command.call_args.args[0].split(" ", 1)[1])["folder"])
        self.status(self.queue.jobs[0], "failed")
        self.c.transferAction(self.queue.jobs[0]["id"], "retry")
        self.assertTrue(json.loads(self.command.call_args.args[0].split(" ", 1)[1])["folder"])
        path = self.paths.downloads / "假期 (1)"
        path.mkdir()
        self.status(self.queue.jobs[0], "done", saved=path.name, total=0)
        self.assertIsNone(self.queue.lookup(PHONE_ROOT + "/假期"))
        self.assertEqual(self.queue.local_file(self.queue.jobs[0], allow_folder=True), path)

    def test_phone_rejection_and_no_space_leave_retryable_records(self):
        for status, hint in (("rejected", "手机已拒绝"), ("no_space", "手机空间不足"), ("timeout", "确认超时")):
            self.c.download(0)
            self.status(self.queue.jobs[0], status)
            self.assertEqual(self.c.transfers[0]["status"], hint)
            self.assertTrue(self.c.transfers[0]["retry"])
        self.assertEqual(self.c.activeTransfers, 0)

    def guard_fixture(self, *, guarded_upload=True):
        self.remote = PHONE_ROOT + "/报告.txt"
        self.local = self.paths.downloads / "报告 (1).txt"
        self.local.write_text("original")
        self.c._selection = 8
        self.c.data.update(managementReady=True, multiDevice=True)
        state = dict(connected=True, multi_device=True, device_id="AA", selection=8, file_watch_api=1,
                     file_ready=True, management_ready=True, transfer_api=1)
        if guarded_upload:
            state["edit_guard_api"] = 1
        self.state.write_text(json.dumps(state))
        self.queries = []
        self.enterContext(patch.object(self.c, "write_file_request", side_effect=lambda q: self.queries.append(q) or True))
        self.now = 10
        self.enterContext(patch("edit_checks.time.monotonic", side_effect=lambda: self.now))
        self.assertTrue(self.c.watch_local_edit(self.local,self.remote))
        self.assertEqual(self.queries[0]["body"], dict(deviceId="AA",list=[self.remote]))
        self.assertEqual(self.queries[0]["api"], "file.info.search")
        self.checks = self.c.editChecks
        return state

    def guard_reply(self, size=8, seconds=1, **changes):
        req = self.queries.pop(0)
        data = [dict(filePath=self.remote, fileType="unknown", fileSize=size,
                     lastModifyDate=f"2026/12/31 23:10:{seconds:02d}")]
        reply = dict(api=req["api"], sessionId=req["sessionId"], deviceId="aa", statusCode=200,
                     result={"result":json.dumps(data)}) | changes
        self.c.oshare.readAll = lambda: (json.dumps(reply)+"\n").encode()
        self.c.read_oshare()
        return reply

    def guard_save(self, content="local edit"):
        self.local.write_text(content)
        self.c.check_edit_watches()
        self.assertFalse(self.queries)
        self.now += 2
        self.c.check_edit_watches()

    def test_phone_list_minute_labels_and_numeric_millis_match_oshare_detail_seconds(self):
        from native_backend import normalize_file_response
        from edit_checks import source_time
        self.guard_fixture()
        for timestamp, seconds, conflict in [(None, 37, False), (1_800_000_037_123, 37, False),
                                             (1_800_000_037_123, 38, True)]:
            self.c.stopEditWatches()
            self.queries.clear()
            row = dict(filePath=self.remote, fileSize=8, lastModifyDate="2026/12/31 23:10", dataModified=timestamp)
            item, = normalize_file_response({"result": [row]}, PHONE_ROOT)
            if timestamp:
                self.assertEqual(item["mtime"], timestamp / 1000)
            self.assertTrue(self.c.watch_local_edit(self.local, self.remote, source_time=source_time(item)))
            self.guard_reply(seconds=seconds)
            self.assertEqual(bool(self.checks.issues), conflict)
        self.command.assert_not_called()

    def test_edited_versions_are_checked_before_each_save_and_after_mobile_confirmation(self):
        self.guard_fixture()
        self.guard_reply()
        self.guard_save()
        self.command.assert_not_called()
        reply = self.guard_reply()
        self.assertEqual(self.command.call_count,1)
        body = json.loads(self.command.call_args.args[0].removeprefix("transfer "))
        st = self.local.stat()
        self.assertEqual(body["edit_guard"], dict(selection=8, dev=st.st_dev, ino=st.st_ino,
            ctime=list(divmod(st.st_ctime_ns,10**9)), mtime=list(divmod(st.st_mtime_ns,10**9)), size=st.st_size))
        self.assertNotIn("edit_guard", self.queue.path.read_text())
        self.c.read_oshare()
        self.assertEqual(self.command.call_count,1)
        first = self.queue.jobs[0]
        self.assertTrue(first["guarded"])
        self.assertEqual(first["target"],self.remote)
        self.guard_save("newer")
        self.assertFalse(self.queries)
        self.status(first,"done",10)
        self.now += 2
        self.checks.tick()
        self.guard_reply(size=10,seconds=2)
        self.now += 2
        self.checks.tick()
        self.guard_reply(size=10,seconds=2)
        self.assertEqual(self.command.call_count,2)
        self.assertFalse(self.checks.issues)
        second = self.queue.jobs[0]
        self.status(second,"failed")
        self.assertTrue(self.checks.issues)
        self.assertFalse(self.c.transfers[0]["retry"])
        with self.assertRaises(ValueError):
            self.queue.act(second["id"],"retry")
        self.assertNotEqual(reply["sessionId"],second["id"])

    def test_edit_conflict_requires_fresh_both_sides_before_explicit_overwrite(self):
        self.guard_fixture()
        self.guard_reply()
        self.guard_save()
        self.guard_reply(size=12, seconds=2)
        self.assertIn("暂停",self.c.watchedEditLabel)
        first = self.checks.issues[0]
        self.assertTrue(first["canReplace"])
        self.assertTrue(self.checks.resolve(first["id"], "replace"))
        self.assertFalse(self.checks.resolve(first["id"], "replace"))
        self.guard_reply(size=12, seconds=3)
        self.command.assert_not_called()
        second = self.checks.issues[0]
        self.assertNotEqual(first["id"],second["id"])
        self.assertTrue(self.checks.resolve(second["id"],"replace"))
        self.guard_reply(size=12, seconds=3)
        self.command.assert_called_once()
        self.assertEqual(self.queue.jobs[0]["action"], "回写")

    def test_editor_keeps_local_file_if_issue_skipped_or_target_changes(self):
        self.guard_fixture()
        self.guard_reply()
        self.checks.invalidate([PHONE_ROOT])
        self.now+=2
        self.checks.tick()
        self.guard_reply(size=9)
        token = self.checks.issues[0]["id"]
        self.local.write_text("more changes")
        self.assertFalse(self.checks.resolve(token, "replace"))
        self.command.assert_not_called()
        item = self.checks.issues[0]
        self.assertFalse(item["canReplace"])
        self.assertTrue(self.checks.resolve(item["id"],"download"))
        self.assertEqual(self.queue.jobs[0]["action"],"下载")
        self.assertTrue(self.checks.resolve(item["id"],"keep"))
        self.assertFalse(self.checks.issues)
        self.assertFalse(self.c.watched_edits)
        self.assertEqual(self.local.read_text(),"more changes")

    def test_failed_timed_out_and_wrong_device_lookups_never_resume_a_write(self):
        state = self.guard_fixture()
        wrong = self.guard_reply(deviceId="bb")
        self.assertFalse(self.checks.issues)
        self.now += 13
        self.checks.tick()
        token = self.checks.issues[0]["id"]
        self.assertFalse(self.checks.resolve(token,"replace"))
        self.assertTrue(self.checks.resolve(token,"check"))
        self.assertNotEqual(wrong["sessionId"], self.queries[0]["sessionId"])
        self.guard_reply(result={"result":[]})
        self.assertFalse(self.checks.issues[0]["canReplace"])
        self.assertTrue(self.checks.resolve(self.checks.issues[0]["id"],"check"))
        self.state.write_text(json.dumps(state|dict(selection=9)))
        self.guard_reply()
        self.assertTrue(self.checks.issues)
        self.command.assert_not_called()
        self.c._clear_files()
        self.assertFalse(self.checks.issues)
        self.assertFalse(self.c.watched_edits)

    def test_late_detail_after_stopping_or_cancelling_is_not_an_upload(self):
        self.guard_fixture()
        self.guard_reply()
        self.guard_save("new text")
        self.assertTrue(self.queries)
        self.c.stopEditWatches()
        self.guard_reply()
        self.command.assert_not_called()
        self.assertFalse(self.c.watched_edits)

    def test_editor_download_cannot_lose_protection_on_an_unreadable_backend_snapshot(self):
        state = self.guard_fixture()
        self.c.stopEditWatches()
        self.queries.clear()
        self.c.editFile(0)
        job = self.queue.jobs[0]
        self.assertEqual(self.c.pending_edits[self.remote]["editPolicy"], 2)
        self.state.write_text("{}")
        with patch("native_controller.QDesktopServices.openUrl", return_value=True):
            self.status(job, "done", saved=self.local.name)
        self.assertTrue(self.checks.issues)
        self.assertFalse(self.queries)
        self.command.reset_mock()
        for change in (dict(selection=True), dict(connected=1), dict(edit_guard_api=0),
                       dict(multi_device=False), dict(transfer_api=True)):
            self.state.write_text(json.dumps(state | change))
            self.assertFalse(self.checks.resolve(self.checks.issues[0]["id"], "check"))
        self.state.write_text(json.dumps(state))
        self.assertTrue(self.checks.resolve(self.checks.issues[0]["id"], "check"))
        self.guard_reply()
        self.assertFalse(self.checks.issues)
        self.command.assert_not_called()

    def test_guarded_editor_waits_for_atomic_saves_but_pauses_on_disappearance_or_links(self):
        self.guard_fixture()
        self.guard_reply()
        self.local.unlink()
        self.checks.tick()
        self.now += 1
        self.local.write_bytes(b"original")
        self.checks.tick()
        self.now += 1
        self.checks.tick()
        self.guard_reply()
        self.assertFalse(self.checks.issues)
        self.local.unlink()
        self.checks.tick()
        self.now += 4
        self.checks.tick()
        self.assertIn("删除", self.checks.issues[0]["reason"])
        other = self.paths.downloads / "not-selected.txt"
        other.write_text("unrelated")
        self.local.symlink_to(other)
        self.assertTrue(self.checks.resolve(self.checks.issues[0]["id"],"check"))
        self.assertFalse(self.checks.issues[0]["canReplace"])
        self.assertFalse(self.queries)
        self.command.assert_not_called()

    def test_guarded_upload_cannot_be_deferred_until_phone_returns(self):
        self.guard_fixture()
        self.guard_reply()
        self.guard_save()
        with patch.object(self.c, "peer_upload_ready", return_value=False):
            self.guard_reply()
        self.assertEqual(self.queue.jobs[0]["state"], "interrupted")
        self.assertTrue(self.checks.issues)
        self.queue.tick()
        self.command.assert_not_called()

    def test_empty_guarded_edit_is_debounced_even_with_directory_changes(self):
        self.guard_fixture(guarded_upload=False)
        self.guard_reply()
        self.local.write_bytes(b"")
        self.checks.tick()
        for _ in range(3):
            self.checks.invalidate([PHONE_ROOT])
            self.now += .4
            self.checks.tick()
        self.assertFalse(self.queries)
        self.now += .5
        self.checks.invalidate([PHONE_ROOT])
        self.checks.tick()
        self.guard_reply()
        self.assertNotIn("edit_guard", self.command.call_args.args[0])
        self.assertEqual(self.queue.jobs[0]["state"], "waiting")

    def test_mobile_change_checks_survive_leaving_the_file_page_only_for_active_edits(self):
        from PySide6.QtNetwork import QLocalSocket
        state = self.guard_fixture()
        self.guard_reply()
        w = self.c.fileWatch
        self.c.data["running"] = True
        self.c.oshare.state = lambda: QLocalSocket.ConnectedState
        w.view(True, False)
        w.tick(state)
        w.view(False, False)
        w.tick(state)
        self.assertEqual(self.command.call_count, 1)
        start = self.command.call_args.args[0]
        self.assertTrue(start.endswith(" on"))
        event = dict(api="file.recently.list", changedFolders=[PHONE_ROOT], selection=8, deviceId="aa")
        self.assertTrue(w.handle(event))
        self.assertFalse(w.dirty)
        self.now += 1
        self.checks.tick()
        self.guard_reply(size=10)
        self.assertEqual(len(self.checks.issues),1)
        w.tick(state)
        self.command.assert_called_with(start.removesuffix("on")+"off")

    def test_large_replacement_is_compared_off_thread_before_phone_lookup(self):
        self.guard_fixture()
        self.guard_reply()
        self.local.write_bytes(b"A" * (2**20))
        self.checks.tick()
        self.now += 2
        self.checks.tick()
        g = self.c.watched_edits[str(self.local)]["check"]
        self.assertFalse(self.queries)
        self.assertTrue(g.hashing)
        digest = g.hashing[1].result(timeout=8)
        self.checks.tick()
        self.assertEqual(g.pending[-1], digest)
        self.local.write_bytes(b"B" * (2**20))
        self.guard_reply()
        self.command.assert_not_called()
        self.assertIsNone(g.sending)

    def test_edit_duplicate_name_uses_committed_copy_and_writeback_target(self):
        original = self.paths.downloads / "报告.txt"
        original.write_text("old")
        self.c.editFile(0)
        self.assertFalse(self.c.watchedEditCount)
        new_copy = self.paths.downloads / "报告 (1).txt"
        new_copy.write_text("new")
        with patch("native_controller.QDesktopServices.openUrl", return_value=True):
            self.status(self.queue.jobs[0], "done", 3, saved=new_copy.name)
        self.assertIn(str(new_copy), self.c.watched_edits)
        new_copy.write_text("saved from editor")
        self.c.check_edit_watches()
        cmd = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
        self.assertEqual(cmd["target"], PHONE_ROOT + "/报告.txt")
        self.assertEqual(cmd["op"], "put_edit")
        self.assertEqual(original.read_text(), "old")

    def test_multiple_saves_coalesce_while_waiting_and_prevent_delete_after_stop(self):
        path = self.paths.downloads / "报告.txt"
        remote = PHONE_ROOT + "/报告.txt"
        path.write_text("original")
        self.assertTrue(self.c.watch_local_edit(path, remote))
        for value in ("a", "ab", "abc", "abcd"):
            path.write_text(value)
            self.c.check_edit_watches()
        self.assertEqual([j["state"] for j in self.queue.jobs], ["queued", "waiting"])
        self.assertEqual(self.command.call_count, 1)
        self.c.watched_edits.clear()
        self.assertEqual(self.queue.pending_writes("aa"), {remote})
        self.assertFalse(self.queue.pending_writes("bb"))
        self.assertFalse(self.c.fileAction("delete", [0], "", self.c.fileRevision))
        self.status(self.queue.jobs[-1], "done")
        self.assertEqual(self.command.call_count, 2)
        self.status(self.queue.jobs[0], "done")
        self.assertFalse(self.queue.pending_writes("aa"))

    def test_empty_edit_must_persist_before_writeback(self):
        path = self.paths.downloads / "保存.txt"
        path.write_text("example")
        self.assertTrue(self.c.watch_local_edit(path, PHONE_ROOT + "/保存.txt"))
        path.write_bytes(b"")
        with patch("native_controller.time.monotonic", return_value=100):
            self.c.check_edit_watches()
            self.c.check_edit_watches()
            self.command.assert_not_called()
        with patch("native_controller.time.monotonic", return_value=102):
            self.c.check_edit_watches()
            self.c.check_edit_watches()
        self.assertEqual(self.command.call_count, 1)
        self.assertEqual(self.queue.jobs[0]["action"], "回写")

    def test_text_preview_and_bad_receipt(self):
        emitted = []
        self.c.previewReady.connect(lambda *args: emitted.append(args))
        self.c.openEntry(0)
        (self.paths.downloads / "报告.txt").write_text("<u>你好</u>")
        self.status(self.queue.jobs[0], "done", 12, saved="报告.txt")
        self.assertEqual(emitted[0][0], "text")
        self.assertEqual(emitted[0][-1], "<u>你好</u>")
        self.c.openEntry(0)
        self.status(self.queue.jobs[0], "done", 17, saved="../outside.txt")
        self.assertEqual(len(emitted), 1)

    def test_per_phone_order_and_late_events_do_not_move_work(self):
        self.c.data["multiDevice"] = True
        self.state.write_text('{"connected":true,"device_id":"AA","file_ready":true}')
        self.c.downloadFiles([0, 1])
        second, first = self.queue.jobs
        self.state.write_text('{"connected":true,"device_id":"BB","file_ready":true}')
        self.c._active_device = "bb"
        self.c._ready_peers.add("bb")
        self.c.downloadFiles([1])
        other = self.queue.jobs[0]
        self.assertEqual((first["state"], second["state"], other["state"]), ("waiting", "queued", "waiting"))
        self.status(other, "done", 1)
        self.assertEqual(other["state"], "waiting")
        self.status(first, "done", 30)
        self.assertEqual(second["state"], "waiting")
        commands = [json.loads(c.args[0].split(" ", 1)[1]) for c in self.command.call_args_list]
        self.assertEqual([c["device"] for c in commands], ["aa", "bb", "aa"])
        self.queue.act(second["id"], "cancel")
        self.command.assert_called_with("peer aa cancel_transfer " + second["id"])
        self.queue.interrupt("aa")
        self.status(second, "done", 30)
        self.assertEqual(second["state"], "interrupted")
        self.assertEqual(other["state"], "waiting")

    def test_upload_picker_preserves_directory_and_expires_across_reselection(self):
        path = self.paths.config / "电脑文档.txt"
        path.write_text("local")
        url = QUrl.fromLocalFile(str(path))
        self.c.data["multiDevice"] = True
        state = dict(connected=True, device_id="AA", file_ready=True, multi_device=True, selection=1)
        self.state.write_text(json.dumps(state))
        self.c._selection = 1
        self.assertTrue(self.c.beginUpload(PHONE_ROOT + "/Pictures"))
        self.c._active_device = "bb"
        self.c.finishUpload([url])
        self.assertFalse(self.queue.jobs)
        self.c._active_device = "aa"
        self.assertTrue(self.c.beginUpload(PHONE_ROOT + "/Pictures"))
        self.state.write_text(json.dumps(dict(state, selection=3)))
        self.c.finishUpload([url])
        self.assertFalse(self.queue.jobs)
        self.c._selection = 3
        self.assertTrue(self.c.beginUpload(PHONE_ROOT + "/Pictures"))
        self.c.data["remotePath"] = PHONE_ROOT + "/Documents"
        self.c.finishUpload([url])
        self.assertEqual(self.queue.jobs[0]["target"], PHONE_ROOT + "/Pictures")
        self.c.finishUpload([url])
        self.assertEqual(len(self.queue.jobs), 1)

    def test_do_not_open_launchers_or_write_back_links(self):
        path = self.paths.downloads / "untrusted.desktop"
        path.write_text("not an editor document")
        self.c.data["files"] = [dict(name=path.name, path=PHONE_ROOT + "/" + path.name, is_dir=False)]
        self.c.editFile(0)
        self.assertFalse(self.queue.jobs)
        local = self.paths.downloads / "edit.txt"
        local.write_text("initial")
        self.assertTrue(self.c.watch_local_edit(local, PHONE_ROOT + "/edit.txt"))
        local.unlink()
        local.symlink_to(path)
        self.c.check_edit_watches()
        self.assertFalse(self.c.watched_edits)
        self.c.upload([QUrl.fromLocalFile(str(local))])
        self.assertFalse(self.queue.jobs)

    def test_change_folder_blocks_active_jobs_and_keeps_old_downloads_after_restart(self):
        old = self.paths.downloads / "报告.txt"
        old.write_text("old")
        new = self.paths.config.parent / "新目录"
        new.mkdir()
        new_url = QUrl.fromLocalFile(str(new))
        self.c.download(0)
        self.assertFalse(self.c.setDownloads(new_url))
        self.assertEqual(self.c.downloadsPath, str(old.parent))
        job = self.queue.jobs[0]
        self.status(job, "done", 3, saved=old.name)
        # Read the previous version's history (filename only), then migrate it.
        job.pop("directory")
        self.queue.save()
        self.c.transfer_queue = TransferQueue(self.c)
        self.assertFalse(self.c.setDownloads(QUrl("file://host/other")))
        self.assertTrue(self.c.setDownloads(new_url))
        self.assertEqual(self.c.downloadsPath, str(new))
        self.assertEqual(self.c._remote_bridge.paths.downloads, new)
        (new / old.name).write_text("new")
        reloaded = TransferQueue(self.c)
        self.assertEqual(reloaded.lookup(job["path"]), old)
        self.assertNotIn(str(old.parent), repr(self.c.transfers))
        with patch("native_controller.QProcess.startDetached", return_value=(False, 0)), \
                patch("native_controller.QDesktopServices.openUrl") as launch:
            self.c.transferAction(job["id"], "locate")
            launch.assert_called_once_with(QUrl.fromLocalFile(str(old.parent)))
        self.c.download(0)
        self.queue = self.c.transfer_queue
        self.status(self.queue.jobs[0], "done", 3, saved=old.name)
        self.assertEqual(self.queue.lookup(job["path"]), new / old.name)
        self.assertEqual(old.read_text(), "old")

    def test_change_folder_requires_idle_sessions_and_writable_settings(self):
        url = QUrl.fromLocalFile(str(self.paths.runtime))
        for attr in ("remoteActive", "remoteBusy"):
            with patch.dict(self.c.data, {attr: True}):
                self.assertFalse(self.c.setDownloads(url))
        with patch.dict(self.c.watched_edits, {"file": {}}):
            self.assertFalse(self.c.setDownloads(url))
        with patch("native_backend.save_private_json", side_effect=PermissionError):
            self.assertFalse(self.c.setDownloads(url))
        self.assertEqual(self.paths.downloads, self.c.paths.downloads)

    def test_locate_uses_saved_name_and_never_executes_download(self):
        self.c.download(0)
        saved = self.paths.downloads / "报告 (1).txt"
        saved.write_text("example")
        job = self.queue.jobs[0]
        self.status(job, "done", 7, saved=saved.name)
        with patch("native_controller.QProcess.startDetached", return_value=(True, 101)) as launch:
            self.c.transferAction(job["id"], "locate")
            launch.assert_called_once_with("dolphin", ["--select", str(saved)])
            saved.unlink()
            self.c.transferAction(job["id"], "locate")
            self.assertEqual(launch.call_count, 1)

    def test_dolphin_uses_ui_socket_and_a_stale_selection_is_not_forwarded(self):
        source = self.paths.config / "来自 Dolphin.txt"
        source.write_text("test")
        state = dict(connected=True, multi_device=True, file_ready=True, device_id="AA", transfer_api=1)
        with self.enterContext(socket.socket(socket.AF_UNIX)) as sock, ThreadPoolExecutor(1) as worker:
            sock.settimeout(3)
            sock.bind(str(self.paths.runtime / "ui.sock"))
            sock.listen()
            with patch.object(NativePaths, "connection_state", return_value=state):
                submitted = worker.submit(send_files, self.paths, [str(source)])
                client, _ = sock.accept()
                with client, client.makefile("rb") as stream:
                    request = json.loads(stream.readline())
                    self.assertEqual(request, {"action":"send", "device":"AA", "files":[str(source)]})
                    enqueue_selections(self.c, request)
                    client.sendall(b'{"ok":true}\n')
                submitted.result(timeout=3)
        self.assertEqual(self.queue.jobs[0]["device"], "aa")
        self.state.write_text('{"connected":true,"device_id":"BB"}')
        self.c._active_device = "bb"
        with self.assertRaisesRegex(ValueError, "设备已切换"):
            enqueue_selections(self.c, request)
        self.assertEqual(len(self.queue.jobs), 1)

    def test_thumbnail_bounds_revision_and_active_peer(self):
        from PySide6.QtGui import QImage
        path = self.paths.config / "sample.png"
        self.assertTrue(QImage(2, 2, QImage.Format_ARGB32).save(str(path)))
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        for malicious in ("file:///etc/passwd", "https://example.org/", "A" * 800000, "PHN2Zy8+", {}):
            self.assertFalse(safe_image(malicious))
        self.assertTrue(safe_image(encoded).startswith("data:image/png;base64,"))
        received = []
        self.c.thumbnailReady.connect(lambda *args: received.append(args))
        self.c.thumbnails.enabled = True
        self.assertFalse(self.c.fileThumbnail(1, self.c.fileRevision))
        command = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
        self.assertEqual(command["path"], PHONE_ROOT + "/sample.png")
        session = command["session"]
        message = dict(api="linux.thumbnail", image=encoded, deviceId="BB")
        self.c.thumbnails.handle(session, message)
        self.assertFalse(received)
        self.c.data["fileRevision"] += 1
        self.c.thumbnails.handle(session, dict(message, deviceId="AA"))
        self.assertFalse(received)
        self.assertFalse(self.c.thumbnails.pending)

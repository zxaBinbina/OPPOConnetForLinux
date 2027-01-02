import json
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths, PHONE_ROOT, file_list_request, listing_position, normalize_file_response
from native_controller import NativeController
from phone_files import file_operation_request, operation_succeeded, storage_path
from phone_thumbnails import embedded_image

FILE = dict(name="报告.txt", path=PHONE_ROOT + "/报告.txt", is_dir=False, recycleId=27)
DEVICE = "112233445566"


class FileOperations(unittest.TestCase):
    def test_last_page_is_not_repeated_for_exact_multiples_and_clamped_requests(self):
        for page, total, requested, count, expected in (
                (2, 400, 3, 200, (2, False)), (2, 401, 2, 200, (2, True)),
                (0, -1, 1, 200, (1, True)), (True, 220, 2, 20, (2, False))):
            data = {"pageNo": page, "total": total}
            self.assertEqual(listing_position({"result": {"data": data}}, requested, count), expected)

    def test_inline_thumbnail_rejects_invalid_arrays_and_external_urls(self):
        for data in ([-129], [256], [0] * 98305, [True], [0.0], ["0"], "https://example.org/", "PHN2Zy8+"):
            self.assertFalse(embedded_image(data))

    def test_recycle_ids_are_specific_to_the_trash_and_preserve_explicit_ids(self):
        path = PHONE_ROOT + "/.FileManagerRecycler/123_报告_副本.txt_temp"
        item = dict(filePath=path, fileName="报告_副本", fileId=422, fileType="txt")
        listing = {"result": {"code": 200, "data": {"result": [item]}}}
        ordinary, = normalize_file_response(listing, PHONE_ROOT)
        self.assertIsNone(ordinary["recycleId"])
        self.assertEqual(ordinary["name"], "123_报告_副本.txt_temp")
        for fields, expected in (({}, 422), ({"id": "old"}, "old"), ({"recycleId": 33}, 33)):
            item.update(fields)
            entry, = normalize_file_response(listing, PHONE_ROOT, recycle_bin=True)
            self.assertEqual(entry["name"], "报告_副本.txt")
            purge = file_operation_request(DEVICE, "purge", [entry])
            self.assertEqual(purge["body"]["sourceFileInfo"], [{"data": path, "recycleId": expected}])

    def test_windows_operation_fields(self):
        target = PHONE_ROOT + "/Documents"
        for op, code in [("rename", 1), ("new", 2), ("copy", 3), ("move", 4),
                         ("delete", 5), ("purge", 5), ("restore", 6)]:
            with self.subTest(op=op):
                req = file_operation_request(DEVICE, op, [] if op == "new" else [FILE],
                                             value=target if op in ("copy", "move") else "新名称")
                self.assertEqual(req["api"], "file.operate")
                self.assertEqual(req["body"]["deviceId"], DEVICE)
                b = req["body"]
                self.assertEqual(b["operateType"], code)
                if op in ("copy", "move"):
                    self.assertEqual((b["targetFileInfo"]["data"], b["conflictPolicy"]),
                                     (target, 3 if op == "copy" else 1))
                    self.assertEqual(b["sourceFileInfo"][0]["displayName"], FILE["name"])
                if op in ("rename", "new"):
                    self.assertEqual(b["targetFileInfo"], {"displayName": "新名称"})
                if op in ("purge", "delete"):
                    self.assertEqual(b["option"], 3 if op == "purge" else 2)
                if op == "restore":
                    self.assertEqual(b["sourceFileInfo"], [{"recycleId": 27}])
        for category in (1001, 2050):
            self.assertEqual(file_list_request(DEVICE, PHONE_ROOT, category=category)["body"]["categoryId"], category)

    def test_no_ambiguous_or_invalid_targets(self):
        for raw in ["", "/tmp", PHONE_ROOT, PHONE_ROOT + "/../x", PHONE_ROOT + "/Android/data/pkg",
                    PHONE_ROOT + "/a\nb", "../test", None]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                storage_path(raw)
        for op, items, value in [
            ("new", [], ".."), ("rename", [FILE], "a/b"), ("rename", [FILE, FILE], "x"),
            ("rename", [FILE], "a\0b"), ("copy", [FILE], FILE["path"] + "/dir"),
            ("move", [FILE], PHONE_ROOT), ("purge", [dict(FILE, recycleId="")], ""),
            ("restore", [dict(FILE, recycleId=False)], ""), ("delete", [], ""),
        ]:
            with self.subTest(op=op), self.assertRaises(ValueError):
                file_operation_request(DEVICE, op, items, value=value)

    def test_must_have_positive_operation_result(self):
        operation_succeeded({"statusCode": 0, "result": {"code": 200}})
        for res in [{}, {"result": {}}, {"statusCode": 403, "result": {"code": 200}},
                    {"result": {"code": 501}}, {"result": {"code": 200, "data": {"failCount": 1}}}]:
            with self.assertRaises(ValueError):
                operation_succeeded(res)


class WorkspaceLoopback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["native-tests", "-platform", "offscreen"])

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="qt-file-")))
        paths = NativePaths(*(root / k for k in ("config", "run", "dl", "bin", "log")))
        paths.prepare()
        self.state = paths.runtime / "oplus-connectd-state.json"
        self.state.write_text(json.dumps(dict(device_id=DEVICE, connected=True)))
        with patch("native_controller.detect_interfaces", return_value=[]):
            self.c = NativeController(paths, attach=True)
        self.addCleanup(self.c.shutdown)
        self.c.timer.stop()
        self.c.data.update(connected=True, fileReady=True, files=[FILE])
        self.c._active_device = DEVICE
        self.c.initial_listing_requested = True
        self.toasts = []
        self.c.toast.connect(self.toasts.append)
        listener = self.enterContext(socket.socket(socket.AF_UNIX))
        listener.settimeout(1)
        listener.bind(str(paths.runtime / "oshare"))
        listener.listen()
        self.c.oshare.connectToServer(str(paths.runtime / "oshare"))
        self.assertTrue(self.c.oshare.waitForConnected(500))
        self.peer = self.enterContext(listener.accept()[0])
        self.peer.settimeout(1)
        self.reader = self.enterContext(self.peer.makefile("rb"))

    def read(self):
        self.c.oshare.flush()
        return json.loads(self.reader.readline())

    def send(self, req, result, **extra):
        wire = json.dumps(dict(sessionId=req["sessionId"], api=req["api"], result=result, **extra))
        self.peer.sendall((wire + "\n").encode())
        self.assertTrue(self.c.oshare.waitForReadyRead(500))

    def folder_picker(self, action="copy"):
        c = self.c
        state = dict(device_id=DEVICE, connected=True, selection=8, multi_device=True,
                     management_ready=True, file_ready=False)
        self.state.write_text(json.dumps(state))
        c._selection = 8
        c.data.update(multiDevice=True, fileReady=False, managementReady=True)
        picker = c.phoneFolders
        self.assertTrue(picker.begin(action, [0], c.fileRevision))
        req = self.read()
        self.assertEqual(req["api"], "file.select.path")
        self.assertEqual(req["body"], dict(deviceId=DEVICE, filePath=PHONE_ROOT, pageNo=1, pageSize=50, sortOrder=0))
        self.assertFalse(c.fileBusy)
        return picker, req, state

    def album_fixture(self):
        c = self.c
        state = dict(device_id=DEVICE, connected=True, selection=8, multi_device=True,
                     management_ready=True,file_ready=False)
        self.state.write_text(json.dumps(state))
        c._selection = 8
        c.data.update(multiDevice=True, fileReady=False, managementReady=True, fileCategory=1)
        raw = [dict(key=key+"/", bucketName=name, count=3, coverPath=f"{PHONE_ROOT}/{key}/cover.jpg")
               for key,name in [("DCIM/Camera","相机"),("Pictures/旅行","旅行"),
                                ("Pictures/Screenshots","截图"),("Pictures/旅行/海边","海边")]]
        c.data["files"] = normalize_file_response(dict(result=raw), PHONE_ROOT)
        self.directories = [dict(filePath=row["path"], fileType="files", folderItem=5, fileSize=4096,
                                 lastModifyDate="2026/12/01 12:12:12") for row in c.files]
        return c.albumFolders, state

    def album_reply(self, indices, **kwargs):
        req = self.read()
        self.assertEqual(req["api"], "file.info.search")
        self.assertEqual(req["body"]["list"], [self.c.files[i]["albumRoot"] for i in indices])
        rows = [self.directories[i] for i in indices]
        rows[-1] = rows[-1] | kwargs
        self.send(req, dict(result=json.dumps(rows)), statusCode=200, deviceId=DEVICE)
        return req

    def test_whole_album_delete_is_reviewed_again_and_only_targets_exact_folders(self):
        a, _ = self.album_fixture()
        c = self.c
        self.assertFalse(c.fileAction("delete", [0,1], "", c.fileRevision))
        self.assertFalse(c.fileAction("duplicate", [0], "", c.fileRevision))
        self.assertTrue(a.begin("delete", [0,1], c.fileRevision))
        self.assertTrue(a.loading)
        self.album_reply([0,1])
        self.assertTrue(a.ready)
        self.assertFalse(c.fileBusy)
        self.assertEqual([r["children"] for r in a.rows], [5,5])
        a.submit("")
        a.submit("")
        req = self.album_reply([0,1])
        self.assertFalse(a.ready)
        self.assertTrue(c.fileBusy)
        op = self.read()
        self.assertEqual(op["api"], "file.operate")
        self.assertEqual(op["body"]["operateType"], 5)
        self.assertEqual(op["body"]["option"], 2)
        self.assertEqual(op["body"]["sourceFileInfo"], [
            dict(data=PHONE_ROOT+"/DCIM/Camera"),dict(data=PHONE_ROOT+"/Pictures/旅行")])
        self.send(req, dict(result=self.directories[:2]), statusCode=200, deviceId=DEVICE)
        self.send(op, dict(code=200), statusCode=200, deviceId=DEVICE)
        self.assertEqual(self.read()["api"],"file.category.query")

    def test_album_folder_rename_must_recheck_metadata_and_active_editor(self):
        a, _ = self.album_fixture()
        self.assertTrue(a.begin("rename", [0], 0))
        self.album_reply([0])
        a.submit("../other")
        self.assertTrue(a.error)
        self.assertFalse(a.loading)
        a.submit("新目录")
        self.album_reply([0],folderItem=6)
        self.assertFalse(a.ready or self.c.fileBusy)
        self.assertIn("改变",a.error)
        self.assertTrue(a.begin("rename", [0], 0))
        self.album_reply([0])
        a.submit("新目录")
        self.c.pending_edits[PHONE_ROOT+"/DCIM/Camera/doc.txt"] = dict(tracked=True)
        self.album_reply([0])
        self.assertIn("监听", a.error)
        self.assertFalse(self.c.fileBusy)
        self.c.pending_edits.clear()
        self.assertTrue(a.begin("rename", [0], 0))
        self.album_reply([0])
        a.submit("新目录")
        self.album_reply([0])
        req = self.read()
        self.assertEqual(req["body"]["targetFileInfo"], dict(displayName="新目录"))
        self.assertEqual(req["body"]["sourceFileInfo"], [dict(data=PHONE_ROOT+"/DCIM/Camera")])

    def test_album_copy_picker_rechecks_folder_after_destination_review(self):
        a,_ = self.album_fixture()
        p = self.c.phoneFolders
        self.assertTrue(p.begin("album_copy", [1], 0))
        req = self.read()
        self.assertEqual(req["api"], "file.select.path")
        self.send(req, dict(code=200, data=dict(currentPath=PHONE_ROOT,pageNo=1,result=[],total=0)),deviceId=DEVICE)
        self.assertFalse(p.submit(PHONE_ROOT+"/Pictures/旅行/子目录",3,True))
        self.assertTrue(p.submit(PHONE_ROOT,3,False))
        self.assertEqual(a.destination, PHONE_ROOT)
        self.album_reply([1])
        self.assertFalse(self.c.fileBusy)
        a.submit("")
        self.album_reply([1])
        op = self.read()
        self.assertEqual(op["body"]["operateType"], 3)
        self.assertEqual(op["body"]["conflictPolicy"],3)
        self.assertEqual(op["body"]["sourceFileInfo"],[dict(data=PHONE_ROOT+"/Pictures/旅行",displayName="旅行")])

    def test_unknown_merged_and_overlapping_albums_cannot_be_folder_sources(self):
        a, _ = self.album_fixture()
        for indices in ([0,0], [1,3], [2], [-1], [5], [True], [2,1], []):
            self.assertFalse(a.begin("delete", indices, 0))
        self.assertFalse(a.begin("rename", [0,1], 0))
        self.assertFalse(a.begin("purge", [0], 0))
        self.assertFalse(a.begin("delete", [0], 7))
        original = self.c.files[0]
        for change in [dict(cover=""),dict(cover=PHONE_ROOT+"/x.jpg"),dict(bucket="invalid"),
                       dict(albumRoot=PHONE_ROOT),dict(is_dir=False),dict(path=original["cover"])]:
            self.c.data["files"][0] = original | change
            self.assertFalse(a.begin("delete",[0],0))
        self.assertFalse(self.c.fileBusy)

    def test_album_review_late_replies_changes_and_timeouts_do_not_mutate(self):
        a, state = self.album_fixture()
        for failure in ("cancel","invalidate","revision","device","timeout","wrong_path","file"):
            self.assertTrue(a.begin("delete",[0],self.c.fileRevision))
            self.album_reply([0])
            a.submit("")
            invalid = {}
            if failure=="cancel":
                a.reset()
            elif failure=="invalidate":
                a.invalidate([PHONE_ROOT+"/DCIM"])
            elif failure=="revision":
                self.c.update(self.c.filesChanged, files=list(self.c.files),fileHint="changed")
            elif failure=="device":
                self.state.write_text(json.dumps(state | dict(selection=9)))
            elif failure=="timeout":
                with patch("album_folders.time.monotonic", return_value=time.monotonic()+15):
                    a.tick()
            elif failure=="wrong_path":
                invalid["filePath"]=PHONE_ROOT+"/unrelated"
            else:
                invalid["fileType"]="image"
            self.album_reply([0], **invalid)
            self.assertFalse(self.c.fileBusy or a.ready or a.loading, failure)
            self.state.write_text(json.dumps(state))

    def test_destination_pagination_filters_nonfolders_and_keeps_main_selection(self):
        p, req, state = self.folder_picker()
        def listing(page, rows, total, path=PHONE_ROOT):
            return dict(code=200, data=dict(currentPath=path, pageNo=page, result=rows, total=total))
        dirs = [dict(filePath=f"{PHONE_ROOT}/folder{i}", fileType="files") for i in range(50)]
        self.send(req, listing(1, dirs, 55), deviceId=DEVICE)
        self.assertEqual((p.page, p.valid, p.hasNext, len(p.folders)), (1, True, True, 50))
        p.turn(1)
        req = self.read()
        self.assertEqual(req["body"]["pageNo"], 2)
        self.assertFalse(p.submit(PHONE_ROOT, 1, False))
        rows = [dict(filePath=f"{PHONE_ROOT}/文件", fileType="text"),
                dict(filePath=f"{PHONE_ROOT}/.hidden", fileType="files"),
                dict(filePath=f"{PHONE_ROOT}/Android/data", fileType="files"),
                dict(filePath=f"{PHONE_ROOT}/d/nested", fileType="files"),
                dict(filePath=f"{PHONE_ROOT}/文档", fileType="files")]
        self.send(req, listing(2, rows, 55), deviceId=DEVICE)
        path = PHONE_ROOT + "/文档"
        self.assertEqual(p.folders, [dict(name="文档", path=path)])
        self.assertFalse(p.hasNext)
        p.browse(path)
        req = self.read()
        self.send(req, listing(1, [], 0, path), deviceId=DEVICE)
        self.assertTrue(p.valid and p.canGoUp)
        self.assertEqual((self.c.files, self.c.fileRevision, self.c.pageNumber), ([FILE], 0, 1))
        self.assertFalse(p.submit(path, 2, False))
        self.assertTrue(p.submit(path, 1, False))
        operation = self.read()
        self.assertEqual(operation["api"], "file.operate")
        body = operation["body"]
        self.assertEqual((body["operateType"], body["conflictPolicy"], body["targetFileInfo"]["data"]), (3, 1, path))
        self.assertEqual(body["sourceFileInfo"][0]["data"], FILE["path"])

    def test_picker_never_uses_fallback_root_or_earlier_request(self):
        p, first, state = self.folder_picker("move")
        unused = dict(data=dict(currentPath=PHONE_ROOT, pageNo=1, result=[], total=0))
        p.browse(PHONE_ROOT+"/文档")
        second = self.read()
        self.send(first, unused, deviceId=DEVICE)
        self.assertTrue(p.loading)
        self.send(second, unused, deviceId="other")
        self.assertTrue(p.loading)
        self.send(second, unused, deviceId=DEVICE)
        self.assertFalse(p.valid or p.loading)
        self.assertIn("其他目录", p.error)
        self.assertFalse(p.submit(PHONE_ROOT, 1, False))
        p.browse(PHONE_ROOT)
        self.read()
        p.tick(time.monotonic() + 15)
        self.assertIn("超时", p.error)
        self.assertFalse(p.submit(PHONE_ROOT+"/Android/obb/data", 1, True))
        self.assertTrue(p.submit(PHONE_ROOT+"/相册", 3, True))
        move = self.read()["body"]
        self.assertEqual((move["operateType"], move["conflictPolicy"]), (4, 3))

    def test_picker_loses_authority_when_owner_or_selection_changes(self):
        p, req, state = self.folder_picker("move")
        path = PHONE_ROOT+"/文档"
        self.state.write_text(json.dumps(state | dict(selection=9)))
        self.assertFalse(p.submit(path, 1, True))
        self.state.write_text(json.dumps(state))
        self.c.update(self.c.filesChanged, files=[FILE | dict(name="changed")])
        self.assertFalse(p.submit(path, 1, True))
        self.assertFalse(self.c.fileBusy or p.valid)
        self.assertEqual(p.folders, [])

    def metadata(self):
        state = dict(device_id=DEVICE, connected=True, selection=8, multi_device=True,
                     management_ready=True, file_ready=False)
        self.state.write_text(json.dumps(state))
        self.c._selection = 8
        self.c.data.update(multiDevice=True, fileReady=False, managementReady=True)
        meta = self.c.fileMetadata
        meta.setActive(True)
        meta.tick()
        req = self.read()
        self.assertEqual((req["api"], req["body"]), ("file.root", {"deviceId": DEVICE}))
        return meta, req, state

    def test_menu_uses_only_this_sessions_categories_and_advertised_packages(self):
        c = self.c
        meta, req, state = self.metadata()
        raw = [{"id": 2049, "count": -1}, {"id": 2048}, {"id": 1, "count": 0}, {"id": 1001, "count": 12},
               {"id": 512, "pkgName": "com.example.docs", "name": "文档", "count": 8},
               {"id": 512, "pkgName": "com.whatsapp", "name": "消息", "count": 1003},
               {"id": 512, "pkgName": "com.example.chat", "name": "消息", "count": 2},
               {"id": 512, "pkgName": "com.example.chat", "name": "重复", "count": 4},
               {"id": 512, "pkgName": "bad/../path", "name": "无效", "count": 9},
               {"id": 512, "pkgName": "com.other.example", "name": "bad\nname", "count": False}]
        self.send(req, {"data": raw}, deviceId="other")
        self.assertNotIn(514, [row["key"] for row in meta.menu])
        self.send(req, {"data": raw, "code": 200}, deviceId=DEVICE, statusCode=0)
        menu = {row["key"]: row for row in meta.menu}
        self.assertEqual(set(menu), {0, 2048, -1, -2, 1, 1001, 514, 10000, 10001, 10002})
        self.assertEqual((menu[1]["count"], menu[1001]["count"], menu[10001]["count"]), (0, 12, 2))
        self.assertEqual((menu[10002]["label"], menu[10002]["count"]), ("com.other.example", -1))
        c.selectCategory(512)
        self.assertEqual(c.fileCategory, 0)
        for key, package in [(514, "com.whatsapp"), (10001, "com.example.chat"), (10000, "com.example.docs")]:
            c.selectCategory(key)
            listing = self.read()
            b = listing["body"]
            self.assertEqual((b["pageName"], b["categoryId"], b["categoryName"]), (key, 512, package))
            self.send(listing, {"data": []}, deviceId=DEVICE)
        meta.refresh()
        meta.tick()
        refresh = self.read()
        self.send(refresh, {"data": list(reversed(raw))}, deviceId=DEVICE)
        self.assertEqual(meta.source(10000), "com.example.docs")
        meta.reset()
        with self.assertRaises(ValueError):
            meta.source(10000)
        self.assertNotIn(10000, [row["key"] for row in meta.menu])

    def test_root_request_is_independent_and_malformed_or_changed_root_keeps_fallback(self):
        c = self.c
        meta, req, state = self.metadata()
        before = meta.menu
        c.request_files()
        listing = self.read()
        self.send(req, {"data": [{"id": 1}, {"id": 512, "pkgName": "com.invalid.a"}]}, deviceId=DEVICE)
        self.assertEqual(before, meta.menu)
        self.assertTrue(c.loading)
        self.send(listing, {"data": []}, deviceId=DEVICE)
        meta.refresh()
        meta.tick()
        req = self.read()
        self.state.write_text(json.dumps(state | dict(selection=9)))
        self.send(req, {"data": [{"id": 2049}, {"id": 1}]}, deviceId=DEVICE)
        self.assertEqual(meta.menu, before)
        for value in ("../", "com.a\ninvalid", "单词", "test", "org." + "a" * 256):
            with self.assertRaises(ValueError):
                file_list_request(DEVICE, PHONE_ROOT, category=10000, source_package=value)

    def test_detail_uses_exact_path_and_fresh_directory_count_without_mutating_rows(self):
        c = self.c
        meta, root, _ = self.metadata()
        self.send(root, dict(data=[]), deviceId=DEVICE)
        folder = dict(name="目录", path=PHONE_ROOT + "/目录", is_dir=True, typeLabel="文件夹")
        c.update(c.filesChanged, files=[FILE, folder])
        revision = c.fileRevision
        self.assertFalse(meta.inspect(0, revision-1))
        self.assertTrue(meta.inspect(0, revision))
        old = self.read()
        self.assertEqual(old["api"], "file.info.search")
        self.assertEqual(old["body"]["list"], [FILE["path"]])
        self.assertTrue(meta.inspect(1, revision))
        req = self.read()
        response = {"filePath": folder["path"], "fileName": folder["name"], "fileType": "files",
                    "folderItem": 0, "lastModifyDate": "2026/11/01 20:34:02", "fileSize": 4096}
        result = {"result": json.dumps([response])}
        self.send(old, result, deviceId=DEVICE)
        self.assertEqual(meta.detail["children"], -1)
        self.send(req, result, deviceId=DEVICE, statusCode=200)
        self.assertEqual((meta.detail["children"], meta.detail["modified"]), (0, response["lastModifyDate"]))
        self.assertEqual(c.files, [FILE, folder])
        self.assertEqual(c.fileRevision, revision)
        self.assertTrue(meta.inspect(0, revision))
        self.send(self.read(), result, deviceId=DEVICE)
        self.assertIn("列表", meta.detail["status"])
        self.assertEqual(meta.detail["path"], FILE["path"])
        c.update(c.filesChanged, files=[])
        self.assertFalse(meta.detail)

    def test_detail_never_fetches_album_private_or_recycled_paths_and_handles_timeout(self):
        meta, req, _ = self.metadata()
        c = self.c
        self.send(req, dict(data=[]), deviceId=DEVICE)
        for category, extra in [(1001, {}), (1, {"bucket": "Album"}),
                                (0, {"path": PHONE_ROOT + "/Android/data/pkg/x"})]:
            c.update(c.filesChanged, fileCategory=category, files=[FILE | extra])
            self.assertTrue(meta.inspect(0, c.fileRevision))
            self.assertEqual(meta.detail["status"], "列表信息")
            if category:
                self.assertFalse(meta.detail["path"])
        c.update(c.filesChanged, fileCategory=0, files=[FILE])
        self.assertTrue(meta.inspect(0, c.fileRevision))
        info = self.read()
        self.assertEqual(info["body"]["list"], [FILE["path"]])
        with patch("phone_metadata.time.monotonic", return_value=time.monotonic() + 14):
            meta.tick()
        self.assertIn("列表", meta.detail["status"])
        self.send(info, dict(result="[]"), deviceId=DEVICE)
        self.assertIn("列表", meta.detail["status"])

    def cast_files(self, *, verified=False, token="a"*32):
        c = self.c
        c._selection = 8
        c.data.update(multiDevice=True, managementReady=True, fileReady=not verified,
                      transport="lan", verifiedDownloadReady=verified, deviceName="投屏设备")
        c._tracked = not verified
        c._ready_peers = set() if verified else {DEVICE}
        state = dict(connected=True, device_id=DEVICE, selection=8, transport="lan", multi_device=True,
                     management_ready=True, file_ready=not verified, cast_export_api=1,
                     transfer_api=0 if verified else 1, verified_download_api=2 if verified else 0)
        self.state.write_text(json.dumps(state))
        window = dict(cid=0, selection=8, instance="e"*16, app="", game=False)
        screen = dict(windows=[window], cast_active=True)
        (c.paths.runtime / "oplus-connectd-screen.json").write_text(json.dumps(screen))
        (c.paths.runtime / "privacy-0.flag").write_text("0")
        item = dict(device=DEVICE, selection=8, instance=window["instance"], approved=False,
                    files=[dict(name=FILE["name"], uri=FILE["path"], size=17)],
                    token=token, expires=int(time.time() * 1000) + 28000)
        path = c.paths.runtime / "oplus-connectd-cast-export.json"
        path.write_text(json.dumps(item))
        return c.castExport, state, screen, item, path

    def test_cast_drop_rechecks_live_ownership_and_archive_identity_before_download(self):
        for i, verified in enumerate((False, True)):
            offer, state, screen, item, path = self.cast_files(verified=verified, token=str(i)*32)
            c = self.c
            with patch.object(c, "command", return_value=True) as command:
                offer.sync(state, screen)
                self.assertTrue(offer.pending)
                self.assertEqual(offer.needsVerification, verified)
                self.assertEqual(offer.files[0]["name"], FILE["name"])
                (offer.accept if verified else offer.verifyAndAccept)()
                command.assert_not_called()
                (offer.verifyAndAccept if verified else offer.accept)()
                command.assert_called_once_with(f"window {item['instance']} export_review {item['token']} accept 0")
                self.assertFalse(offer.pending)
                self.assertFalse(c.transfer_queue.jobs)
                path.write_text(json.dumps(item | dict(approved=True)))
                offer.sync(state, screen)
                check = self.read()
                self.assertEqual(check["api"], "file.info.search")
                self.assertEqual(check["body"]["list"], [FILE["path"]])
                row = dict(filePath=FILE["path"], fileName=FILE["name"], fileType="text", fileSize=17,
                           lastModifyDate="2026/11/01 18:00:23")
                self.send(check, {"result": json.dumps([row])}, deviceId="other")
                self.assertFalse(c.transfer_queue.jobs)
                self.send(check, {"result": json.dumps([row])}, deviceId=DEVICE)
                self.assertEqual(len(c.transfer_queue.jobs), 1)
                sent = json.loads(command.call_args.args[0].removeprefix("transfer "))
                self.assertEqual((sent["device"], sent["op"], sent["path"]), (DEVICE, "get", FILE["path"]))
                self.assertEqual(sent.get("verify_adb", False), verified)
                offer.sync(state, screen)
                self.assertFalse(offer.pending)
                self.assertNotIn("verify_adb", c.transfer_queue.jobs[0])
                c.transfer_queue.jobs.clear()
                c.transfer_queue.activity.clear()

    def test_cast_drag_rejects_game_switch_private_multi_expiry_and_replaced_files(self):
        c = self.c
        offer, state, screen, item, path = self.cast_files()
        with patch.object(c, "command", return_value=True) as command:
            for change in [dict(approved=True), dict(selection=10), dict(device="another"), dict(expires=13),
                           dict(instance="5"*16), dict(files=[dict(uri="content://1", name="1", size=7)])]:
                path.write_text(json.dumps(item | change))
                offer.sync(state, screen)
                self.assertFalse(offer.pending)
            path.write_text(json.dumps(item))
            win = screen["windows"][0]
            for windows in ([], [win, win], [win | dict(game=True)], [win | dict(app="com.app.browser")]):
                offer.sync(state, dict(windows=windows))
                self.assertFalse(offer.pending)
            offer.sync(dict(state, transport="usb"), screen)
            self.assertFalse(offer.pending)
            offer.sync(state, screen)
            self.assertTrue(offer.pending)
            (c.paths.runtime / "privacy-0.flag").write_text("1")
            offer.accept()
            self.assertFalse(offer.pending)
            command.assert_not_called()
            for i, change in enumerate([dict(fileSize=18), dict(fileType="files"), dict(filePath="/storage/emulated/0/x")]):
                offer, state, screen, item, path = self.cast_files(token=str(i)*32)
                offer.sync(state, screen)
                offer.accept()
                path.write_text(json.dumps(item | dict(approved=True)))
                offer.sync(state, screen)
                check = self.read()
                row = dict(filePath=FILE["path"], fileType="text", fileSize=17, lastModifyDate="2026/11/01 18:00:23")
                self.send(check, {"result": [row | change]}, deviceId=DEVICE)
                self.assertFalse(c.transfer_queue.jobs)
                self.assertIn("未开始", self.toasts[-1])

    def test_tray_recent_request_without_full_transfer_is_independent_and_scoped(self):
        c = self.c
        c.data.update(fileReady=False, managementReady=True, multiDevice=True)
        c._selection = 4
        self.state.write_text(json.dumps(dict(device_id=DEVICE, connected=True, selection=4, multi_device=True,
                                              file_ready=False, management_ready=True)))
        self.assertTrue(c.request_files())
        c.refreshRecent()
        c.refreshRecent()
        listing, recent = self.read(), self.read()
        rev = c.recentRevision
        self.assertEqual(recent["body"]["categoryId"], 2049)
        self.assertEqual(recent["body"]["pageSize"], 3)
        self.send(recent | {"api": "file.path.list"}, [FILE], deviceId=DEVICE)
        self.assertFalse(c.recentFiles)
        self.send(recent, [FILE], deviceId=DEVICE)
        self.assertGreater(c.recentRevision, rev)
        self.assertEqual(c.recentFiles[0]["name"], FILE["name"])
        self.assertTrue(c.loading)
        self.send(listing, [], deviceId=DEVICE)
        self.assertFalse(c.loading or c.files)

    def test_view_preferences_are_private_per_device_and_resolve_app_categories_by_package(self):
        from file_views import FileViews
        c = self.c
        c.fileMetadata._sources[10017] = ("org.example.notes", "我的笔记", 2)
        c.update(c.filesChanged, fileCategory=10017, fileSort=7, fileReverse=True)
        c.toggleFileView()
        path = c.file_views.path
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(DEVICE, path.read_text())
        self.assertNotIn("org.example", path.read_text())
        views = FileViews(c)
        c.fileMetadata._sources[10020] = c.fileMetadata._sources.pop(10017)
        self.assertEqual(views.open(10020),
                         dict(fileSort=7, fileReverse=True, fileGrid=False, filePages=0))
        self.assertTrue(views.open(10017)["fileGrid"])
        self.assertEqual(views.open(0), dict(fileSort=0,fileReverse=False,fileGrid=True,filePages=0))
        c._active_device = "aabb"
        self.assertEqual(views.open(10020), dict(fileSort=9,fileReverse=False,fileGrid=True,filePages=0))
        c.update(c.filesChanged, fileCategory=1)
        views.remember()
        self.assertEqual(views.open(1), dict(fileSort=9,fileReverse=False,fileGrid=False,filePages=0))
        key = views._key(1)
        for malformed in ("[", "null", json.dumps({key:[True,0,False]}), json.dumps({key:[7,False,0]})):
            path.write_text(malformed)
            self.assertTrue(FileViews(c).open(1)["fileGrid"])

    def test_reversing_a_three_page_listing_uses_the_last_scanner_page_and_original_thumbnail_offsets(self):
        c = self.c
        self.state.write_text(json.dumps(dict(device_id=DEVICE, connected=True, selection=8, multi_device=True,
                                              management_ready=True, file_ready=False)))
        c._selection = 8
        c.data.update(multiDevice=True, fileReady=False, managementReady=True)
        rows = [dict(filePath=PHONE_ROOT+f"/{i}.jpg", fileSize=i) for i in range(1,406)]
        def page(n):
            return {"data": {"pageNo":n, "total":405, "result":rows[(n-1)*200:n*200]}}
        c.sortFiles(0)
        probe = self.read()
        self.assertTrue(c.fileReverse and c.loading)
        self.assertEqual((probe["body"]["pageNo"],probe["body"]["sortOrder"]),(1,0))
        self.send(probe, page(1))
        self.assertFalse(c.files)
        last = self.read()
        self.assertEqual(last["body"]["pageNo"],3)
        self.send(last, page(3))
        self.assertEqual((c.pageNumber,c.filePages,c.hasNextPage), (1,3,True))
        self.assertEqual([row["size"] for row in c.files], [405,404,403,402,401])
        c.fileThumbnail(0, c.fileRevision)
        thumb = self.read()
        self.assertEqual((thumb["body"]["pageNo"],thumb["body"]["pageSize"]), (51,8))
        c.nextPage(1)
        middle = self.read()
        self.assertEqual(middle["body"]["pageNo"],2)
        self.send(middle, page(2))
        self.assertEqual((c.pageNumber, c.files[0]["size"]), (2,400))
        c.nextPage(1)
        first = self.read()
        self.assertEqual(first["body"]["pageNo"],1)
        self.send(first,page(1))
        self.assertEqual((c.pageNumber,c.hasNextPage,c.files[-1]["size"]), (3,False,1))
        c.sortFiles(0)
        self.assertFalse(c.fileReverse)
        forward = self.read()
        self.send(forward,page(1))
        self.assertEqual(c.files[1]["name"],"2.jpg")
        self.assertEqual((c.pageNumber,c.hasNextPage), (1,True))

    def test_changing_totals_cannot_make_reversed_page_refresh_loop(self):
        c = self.c
        rows = [dict(filePath=PHONE_ROOT+f"/{i}.txt") for i in range(200)]
        c.sortFiles(0)
        req = self.read()
        self.send(req, {"data": {"pageNo":1, "total":400, "result":rows}})
        second = self.read()
        self.send(second, {"data":{"pageNo":2,"total":600,"result":rows}})
        self.assertFalse(c.requests or c.loading or c.files)
        self.assertIn("刷新", c.fileHint)
        c.refreshFiles()
        req = self.read()
        self.assertEqual(req["body"]["pageNo"],3)
        self.send(req, {"data":{"pageNo":1,"total":12,"result":rows[:12]}})
        self.assertEqual((c.filePages,c.pageNumber,c.hasNextPage), (1,1,False))
        c.refreshFiles()
        req = self.read()
        self.send(req, rows)
        self.assertIn("仅本页倒序", c.fileHint)
        self.assertTrue(c.hasNextPage)

    def test_sort_headings_group_folders_and_ignore_replies_for_other_operations(self):
        c = self.c
        rows = [dict(filePath=PHONE_ROOT+"/"+name, fileSize=size, fileType=kind)
                for name,size,kind in [("b.txt",9,"text"), ("z",0,"files"), ("a.png",1,"image")]]
        for order,names in [(7,["z","b.txt","a.png"]), (7,["z","a.png","b.txt"]),
                            (2,["z","a.png","b.txt"]), (2,["b.txt","a.png","z"])]:
            c.sortFiles(order)
            req = self.read()
            self.assertEqual(req["body"]["sortOrder"],order)
            self.send(req | dict(api="file.info.search"),rows)
            self.assertTrue(c.loading)
            self.send(req,rows)
            self.assertEqual([row["name"] for row in c.files],names)
        c.selectCategory(2048)
        self.assertEqual(self.read()["body"]["sortOrder"],9)
        c.selectCategory(0)
        req = self.read()
        self.assertEqual(req["body"]["sortOrder"],2)
        self.assertTrue(c.fileReverse)

    def inline_listing(self):
        c = self.c
        state = dict(device_id=DEVICE, connected=True, selection=8, multi_device=True,
                     management_ready=True, file_ready=False)
        self.state.write_text(json.dumps(state))
        c._selection = 8
        c.data.update(multiDevice=True, fileReady=False, managementReady=True)
        self.assertTrue(c.request_files(2))
        req = self.read()
        self.assertFalse(req["body"]["needThumbnail"])
        rows = [{"fileName": f"{idx}.jpg", "filePath": PHONE_ROOT + f"/{idx}.jpg", "fileSize": 20,
                 "lastModifyDate": "2026/11/01 18:00:23"} for idx in range(17, 0, -1)]
        self.send(req, {"data": {"result": rows, "pageNo": 2, "total": 217}}, deviceId=DEVICE)
        self.assertEqual(c.pageNumber, 2)
        self.assertFalse(c.hasNextPage or c.thumbnails.enabled)
        return rows, state

    def test_embedded_preview_batches_follow_raw_order_and_recheck_item_identity(self):
        from PySide6.QtGui import QImage
        rows, state = self.inline_listing()
        received = []
        c = self.c
        c.thumbnailReady.connect(lambda *a: received.append(a))
        path = c.paths.config / "img.png"
        img = QImage(68, 68, QImage.Format_RGB32)
        img.fill(0xff4477ee)
        self.assertTrue(img.save(str(path)))
        data = [b if b < 128 else b - 256 for b in path.read_bytes()]
        self.assertTrue(embedded_image(data).startswith("data:image/png;base64,"))
        idx = [r["name"] for r in c.files].index("17.jpg")
        self.assertNotEqual(idx, 0)
        rev = c.fileRevision
        self.assertFalse(c.fileThumbnail(idx, rev))
        self.assertFalse(c.fileThumbnail(idx, rev))
        req = self.read()
        self.assertTrue(req["body"]["needThumbnail"])
        self.assertEqual((req["api"], req["body"]["pageNo"], req["body"]["pageSize"]),
                         ("file.path.list", 26, 8))
        c.fileThumbnail(0, rev)
        payload = {"data": {"result": [dict(rows[0], thumbnailData=data),
                                       dict(rows[1], fileSize=9999, thumbnailData=data),
                                       dict(rows[-1], thumbnailData=data)]}}
        self.send(req, payload, deviceId="other")
        self.assertFalse(received)
        self.send(req, payload, deviceId=DEVICE)
        self.assertEqual(received, [(idx, rev, embedded_image(data))])
        self.assertEqual(c.fileThumbnail(idx, rev), embedded_image(data))
        self.assertTrue(all("thumbnailData" not in row for row in c.files))
        req2 = self.read()
        self.assertEqual(req2["body"]["pageNo"], 28)
        self.state.write_text(json.dumps(state | {"selection": 9}))
        self.send(req2, {"data": {"result": [dict(rows[-1], thumbnailData=data)]}}, deviceId=DEVICE)
        self.assertEqual(len(received), 1)
        self.assertFalse(c.loading)

    def test_inline_batch_errors_do_not_change_the_main_listing(self):
        c = self.c
        self.inline_listing()
        original = list(c.files)
        revision = c.fileRevision
        for name in ("17.jpg", "9.jpg", "1.jpg"):
            c.fileThumbnail([row["name"] for row in original].index(name), revision)
        self.send(self.read(), {"code": 403}, deviceId=DEVICE)
        self.send(self.read(), {"data": {"result": [{}] * 10}}, deviceId=DEVICE)
        self.assertFalse(c.thumbnails.inline.pending)
        self.assertEqual((c.files, c.fileRevision), (original, revision))
        self.assertFalse(c.thumbnails.cache)
        c._clear_files()
        self.assertFalse(c.thumbnails.inline.queue)

    def test_management_without_transfers_then_late_initialization(self):
        c = self.c
        state = dict(device_id=DEVICE, connected=True, selection=8, multi_device=True,
                     management_ready=True, file_ready=False)
        with patch.object(NativePaths, "backend_available", return_value=True), patch.object(c, "refreshRemoteStatus"):
            self.state.write_text(json.dumps(state))
            c.poll()
            self.assertTrue(c.managementReady)
            self.assertFalse(c.fileReady or c.thumbnails.enabled or c._tracked)
            listing = self.read()
            self.assertEqual(listing["api"], "file.path.list")
            self.send(listing, {"data": {"result": [FILE]}}, deviceId=DEVICE)
            self.assertEqual(c.files[0]["name"], FILE["name"])
            with patch.object(c, "command") as command:
                self.assertFalse(c.beginUpload(PHONE_ROOT))
                c.openEntry(0)
                c.editFile(0)
                c.downloadFiles([0])
                command.assert_not_called()
            with self.assertRaises(ValueError):
                c.transfer_queue.add("下载", [FILE["path"]])
            self.assertFalse(c.transfer_queue.jobs)
            self.assertTrue(c.fileAction("new", [], "测试", c.fileRevision))
            op = self.read()
            self.assertEqual(op["api"], "file.operate")
            self.send(op, {"code": 200}, deviceId=DEVICE)
            self.send(self.read(), {"data": {"result": [FILE]}}, deviceId=DEVICE)
            state.update(file_ready=True, transfer_api=1, thumbnail_api=1)
            self.state.write_text(json.dumps(state))
            c.poll()
            self.assertTrue(c.managementReady and c.fileReady and c.thumbnails.enabled and c._tracked)
            self.assertEqual(c.files[0]["name"], FILE["name"])
            self.assertTrue(c.beginUpload(PHONE_ROOT))
            state.update(selection=9, management_ready=False, file_ready=False)
            self.state.write_text(json.dumps(state))
            self.assertFalse(c.request_files())
            c.poll()
            self.assertFalse(c.files or c.fileReady or c.managementReady)

    def test_ai_push_without_session_handles_replay_stale_devices_and_late_sources(self):
        search = self.c.search
        search.ask("查找旅行计划")
        old = self.read()
        search.ask("查找旅行文件")
        req = self.read()
        self.assertEqual(req["api"], "ask.query")
        self.assertEqual(req["body"]["queryScope"], 37)
        self.send(req, {"aiStatusCode": 0}, deviceId=DEVICE, statusCode=0)

        def push(flag, result, request=req, device=DEVICE, **extra):
            body = dict(queryId=request["body"]["queryId"], flag=flag, result=result, **extra)
            wire = json.dumps(dict(api="push.ai.search", result=body, deviceId=device))
            self.peer.sendall((wire + "\n").encode())
            self.assertTrue(self.c.oshare.waitForReadyRead(500))

        push(3, "stale", request=old, pos=0)
        push(3, "other", device="other", pos=0)
        push(3, "文件", pos=0)
        push(3, "duplicate", pos=0)
        push(3, "。", pos=1, isCompleted=True)
        push(2, [dict(dataType="DOCUMENT", originMetadata=json.dumps({"absolutePath": FILE["path"]})),
                 dict(dataType="PICTURE", originMetadata={"absolutePath": "/tmp/local.jpg"}),
                 dict(dataType="NOTE", originMetadata="broken")])
        self.assertEqual(search.answer, "文件。")
        self.assertEqual([r["path"] for r in search.results], [FILE["path"]])
        revision = search.revision
        self.c._clear_files()
        push(3, "late", pos=2)
        with patch.object(self.c, "_download_items") as download:
            search.act(revision, 0, "download")
            download.assert_not_called()
        self.assertFalse(search.results or search.answer)

    def test_mutation_is_bound_to_snapshot_device_and_session(self):
        c = self.c
        self.assertTrue(c.fileAction("rename", [0], "note.txt", 0))
        command = self.read()
        self.assertTrue(c.fileBusy)
        self.assertFalse(c.fileAction("delete", [0], "", 0))
        self.send(command, {"code": 200}, deviceId="other")
        self.assertTrue(c.fileBusy)
        self.send(command, {"code": 403})
        self.assertFalse(c.fileBusy)
        self.assertIn("403", self.toasts[-1])
        self.assertEqual(c.files, [FILE])
        c.update(c.filesChanged, files=[dict(FILE, name="replacement")])
        self.assertFalse(c.fileAction("delete", [0], "", 0))
        self.state.write_text('{"connected":true,"device_id":"other"}')
        self.assertFalse(c.fileAction("delete", [0], "", c.fileRevision))

    def test_coloros_trash_list_to_restore_round_trip(self):
        c = self.c
        c.selectCategory(1001)
        request = self.read()
        self.assertEqual(request["body"]["categoryId"], 1001)
        path = PHONE_ROOT + "/.FileManagerRecycler/-2032266280_中文.txt_temp"
        self.send(request, {"code": 200, "data": {"result": [
            {"fileName": "中文", "filePath": path, "fileId": 422, "fileSize": 31, "fileType": "txt"}]}})
        self.assertEqual(c.files[0]["name"], "中文.txt")
        self.assertTrue(c.fileAction("restore", [0], "", c.fileRevision))
        restore = self.read()
        self.assertEqual(restore["body"]["sourceFileInfo"], [{"recycleId": 422}])
        self.send(restore, {"code": 200, "data": ""})
        self.assertEqual(self.read()["body"]["categoryId"], 1001)

    def test_clipboard_and_success_refresh(self):
        c = self.c
        self.assertTrue(c.fileAction("cut", [0], "", 0))
        c.data.update(remotePath=PHONE_ROOT + "/Documents", files=[])
        self.assertTrue(c.fileAction("paste", [], "", 0))
        request = self.read()
        self.assertEqual(request["body"]["operateType"], 4)
        self.send(request, {"code": 200})
        self.assertEqual(c.clipboardLabel, "")
        self.assertEqual(self.read()["api"], "file.path.list")
        self.assertEqual(self.read()["api"], "file.category.query")

    def test_timeout_and_edited_file_protection(self):
        c = self.c
        c.pending_edits[FILE["path"]] = {}
        self.assertFalse(c.fileAction("delete", [0], "", 0))
        c.pending_edits.clear()
        self.assertTrue(c.fileAction("delete", [0], "", 0))
        pending = self.read()
        c.workspace.check_timeout(time.monotonic() + 65)
        self.assertFalse(c.fileBusy)
        self.send(pending, {"code": 200})
        self.assertNotIn("成功", self.toasts[-1])

    def test_search_handles_stale_partial_and_out_of_order_answers(self):
        c = self.c
        c.searchPhone("first")
        old, _ = self.read(), self.read()
        c.searchPhone("照片")
        doc, pics = self.read(), self.read()
        self.assertEqual(doc["body"]["searchWord"], "照片")
        self.send(old, {"file": [FILE]})
        self.send(pics, {"gallery": [dict(FILE, path=PHONE_ROOT + "/照片.jpg")]})
        self.assertTrue(c.loading)
        self.send(doc, {"file": [dict(FILE, path=PHONE_ROOT + "/照片.jpg", lastModified=1800000000123), FILE]})
        self.assertEqual(len(c.files), 2)
        self.assertEqual(c.files[0]["searchSource"], 3)
        self.assertEqual(c.files[0]["mtime"], 1800000000.123)
        self.assertEqual(c.files[1]["searchSource"], 1)
        self.assertEqual(c.search.phoneIndices(c.fileRevision, "", 0, 0, 2, 0), [0])
        self.assertEqual(c.search.phoneIndices(c.fileRevision - 1, "", 0, 0, 0, 0), [])
        self.assertFalse(c.loading)
        c.searchPhone("only")
        doc, pics = self.read(), self.read()
        self.send(doc, {"file": [FILE]})
        c.workspace.check_timeout(time.monotonic() + 61)
        self.assertIn("部分", c.fileHint)
        self.send(pics, {"gallery": [FILE]})
        self.assertEqual(len(c.files), 1)
        c.endSearch()
        self.assertEqual(c.files, [FILE])
        self.assertEqual(self.read()["api"], "file.path.list")

    def test_search_empty_results_are_successful_and_local_type_opens_folders(self):
        c = self.c
        c.searchPhone("没有结果")
        for req in [self.read(), self.read()]:
            self.send(req, {})
        self.assertEqual(c.files, [])
        self.assertEqual(c.fileHint, "手机搜索结果 0 项")
        c.searchPhone("样本")
        docs, gallery = self.read(), self.read()
        folder = PHONE_ROOT + "/样本"
        self.send(docs, {"file": [
            {"fileName": "样本", "path": folder, "localType": "files", "fileNum": 2,
             "mediaId": "content://media/external/file/812"},
            {"fileName": "样本.png", "path": folder + "/样本.png", "localType": "image",
             "fileType": "Unknown", "mediaId": "content://media/external/file/813"}]})
        self.send(gallery, {"gallery": [
            {"fileName": "样本.png", "path": folder + "/样本.png", "localType": "image", "mediaId": 813}]})
        self.assertEqual([e["file_id"] for e in c.files], ["812", "813"])
        self.assertTrue(c.files[0]["is_dir"])
        self.assertFalse(c.files[1]["is_dir"])
        c.openEntry(0)
        self.assertEqual(self.read()["body"]["filePath"], folder)

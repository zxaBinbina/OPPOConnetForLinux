from pathlib import Path
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import (
    LanInterface, NativePaths, file_command, file_list_request, normalize_file_response,
    physical_interfaces, send_control,
)


class NativeBackendTests(unittest.TestCase):
    def test_download_directory_persists_and_explicit_env_remains_authoritative(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, OPPO_CONFIG_DIR=str(root), OPPO_DOWNLOAD_DIR="",
                                     OPPO_DEFAULT_DOWNLOAD_DIR=str(root / "default")))
        paths = NativePaths.default()
        self.assertFalse(paths.download_override)
        self.assertEqual(paths.downloads, root / "default")
        self.assertNotIn("OPPO_DOWNLOAD_DIR", paths.environment())
        next_dir = root / "新 目录"
        next_dir.mkdir()
        self.assertEqual(paths.with_downloads(next_dir).downloads, next_dir)
        self.assertEqual(list(next_dir.iterdir()), [])
        self.assertEqual(NativePaths.default().downloads, next_dir)
        self.assertEqual(paths.current_downloads(), next_dir)
        config = root / "download-directory.json"
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        for invalid in [root / "nonexistent", config, Path("relative")]:
            with self.assertRaises((ValueError, OSError)):
                paths.with_downloads(invalid)
            self.assertEqual(paths.current_downloads(), next_dir)
        with patch.dict(os.environ, OPPO_DOWNLOAD_DIR=str(root / "fixed")):
            fixed = NativePaths.default()
            self.assertTrue(fixed.download_override)
            self.assertEqual(fixed.downloads, root / "fixed")
            self.assertEqual(fixed.environment()["OPPO_DOWNLOAD_DIR"], str(root / "fixed"))
            with self.assertRaises(ValueError):
                fixed.with_downloads(next_dir)
        for value in ("../tmp", "/a/../b", "/bad\nfolder", {}, [], None):
            config.write_text(json.dumps(value))
            self.assertEqual(NativePaths.default().downloads, paths.downloads)

    def test_physical_lan_wins_over_vpn_and_loopback(self):
        def interface(name, address, flags=None):
            return {"ifname": name, "flags": flags or ["UP"], "addr_info": [
                {"family": "inet", "local": address, "prefixlen": 24, "scope": "global"}]}
        addresses = [interface("Meta", "198.18.0.1", ["UP", "POINTOPOINT"]),
                     interface("lo", "127.0.0.1"), interface("eno1", "192.168.1.142"),
                     interface("wlp3s0", "192.168.1.141"), interface("mystery", "198.19.0.1"),
                     interface("docker0", "172.17.0.1")]
        self.assertEqual([item.name for item in physical_interfaces(addresses)], ["wlp3s0", "eno1"])

    def test_control_transmits_exact_utf8_paths_through_real_unix_socket(self):
        with tempfile.TemporaryDirectory(prefix="oppo-test-") as temporary:
            root = Path(temporary)
            paths = NativePaths(root / "config", root / "run", root / "downloads", root / "binary", root / "log")
            paths.prepare()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(paths.runtime / "oplus-connectd.sock"))
                listener.listen()
                received = []
                def accept():
                    with listener.accept()[0] as connection:
                        received.append(connection.recv(65536))
                thread = threading.Thread(target=accept)
                thread.start()
                command = file_command("put", ["/tmp/中文 a'b.txt", "/tmp/next.txt"])
                send_control(paths, command)
                thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertEqual(received, [(command + "\n").encode()])
            self.assertEqual(paths.config.stat().st_mode & 0o777, 0o700)

    def test_control_rejects_embedded_commands(self):
        for path in ("a\nput /tmp/other", "a\rdisconnect", "a\0b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                file_command("get", [path])

    def test_file_list_keeps_pagination_and_request_identity(self):
        first = file_list_request("ABCDEF123456", "/storage/emulated/0/中文 目录", 2)
        second = file_list_request("ABCDEF123456", "/storage/emulated/0/中文 目录", 2)
        self.assertEqual(first["body"]["pageNo"], 2)
        self.assertEqual(first["body"]["pageSize"], 200)
        self.assertEqual(first["body"]["filePath"], "/storage/emulated/0/中文 目录")
        self.assertNotEqual(first["sessionId"], second["sessionId"])

    def test_file_categories_keep_the_desktop_page_and_phone_category_distinct(self):
        for page, category, package in [(2048, 2049, None), (4, 4, None),
                                        (512, 512, "com.tencent.mm"), (513, 512, "com.tencent.mobileqq")]:
            with self.subTest(page=page):
                request = file_list_request("A", "/", 2, category=page, sort_order=9)
                self.assertEqual(request["api"], "file.category.query")
                body = request["body"]
                self.assertNotIn("filePath", body)
                self.assertEqual((body["pageName"], body["categoryId"], body.get("categoryName")),
                                 (page, category, package))
                self.assertEqual((body["pageNo"], body["sortOrder"]), (2, 9))

    def test_photo_album_uses_bucket_key_and_formats_phone_timestamp(self):
        message = {"result": {"data": {"list": [{"bucketName": "相机", "bucketId": 34,
                    "key": "DCIM/Camera", "dataModified": 1750000000000}]}}}
        album, = normalize_file_response(message, "/")
        self.assertTrue(album["is_dir"])
        self.assertEqual(album["name"], "相机")
        self.assertRegex(album["modified"], r"^2025/06/\d\d \d\d:\d\d$")
        request = file_list_request("A", "/", category=1, bucket=album["bucket"])
        self.assertEqual(request["api"], "album.set")
        self.assertEqual(request["body"]["bucketKey"], "DCIM/Camera")
        self.assertNotIn("categoryId", request["body"])

    def test_media_store_bucket_directory_is_separate_from_the_album_cover(self):
        from native_backend import album_directory, album_cover, PHONE_ROOT
        path = PHONE_ROOT + "/Pictures/Screenshots"
        cover = PHONE_ROOT + "/DCIM/Screenshots/截图.png"
        for key in ("Pictures/Screenshots/", "Pictures/Screenshots", path + "/"):
            self.assertEqual(album_directory(key),path)
        self.assertEqual(album_cover(path,cover),cover)
        for wrong in (cover+"/..",path+"/sub/cover.png",PHONE_ROOT+"/Download/test.png","",None):
            self.assertFalse(album_cover(path,wrong))
        for key in (True,"","/","Android/data","Android/Obb/","Pictures/../DCIM","DCIM//",
                    "/storage/emulated/1/Pictures","DCIM/\n","DCIM/.private", "图"*300):
            self.assertFalse(album_directory(key))
        data = dict(bucketName="截图", key="Pictures/Screenshots/", coverPath=cover, count=3)
        album, = normalize_file_response({"result":{"data":[data]}},PHONE_ROOT)
        self.assertEqual((album["path"],album["albumRoot"],album["cover"],album["photoCount"]),(path,path,cover,3))
        other, = normalize_file_response({"result":{"data":[dict(bucketName="旧相册",bucketId=44)]}}, PHONE_ROOT)
        self.assertFalse(other["albumRoot"] or other["cover"])

    def test_invalid_or_unsupported_listing_is_not_presented_as_empty(self):
        for params in ({"category": 9999}, {"bucket": "x"}, {"category": 4, "bucket": "x"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                file_list_request("A", "/", **params)
        with self.assertRaisesRegex(ValueError, "全部文件"):
            normalize_file_response({"result": {"code": 404}}, "/")
        for entry in (None, {}, {"path": "/x/../y"}, {"fileName": "x\ny"}, {"name": "a", "fileSize": {1: 2}}):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                normalize_file_response({"result": [entry]}, "/")

    def test_phone_list_formats_and_permission_errors(self):
        response = {"statusCode": 200, "result": {"data": {"result": [
            {"fileName": "中文.txt", "fileSize": 3},
            {"name": "照片", "folder": True, "path": "/storage/emulated/0/DCIM"}]}}}
        items = normalize_file_response(response, "/storage/emulated/0")
        self.assertEqual(items[0]["path"], "/storage/emulated/0/中文.txt")
        self.assertTrue(items[1]["is_dir"])
        self.assertEqual(items[0]["size"], 3)
        with self.assertRaisesRegex(ValueError, "403"):
            normalize_file_response({"statusCode": 403, "msg": "denied"}, "/")

    def test_native_settings_do_not_write_electron_or_default_wine_config(self):
        with tempfile.TemporaryDirectory(prefix="oppo-test-") as temporary:
            root = Path(temporary)
            paths = NativePaths(root / "config", root / "run", root / "downloads", root / "binary", root / "log")
            paths.prepare()
            paths.save_preferences(clipboard=False, notifications=True, hide_details=True)
            config = json.loads((paths.config / "config.json").read_text())
            prefs = config["castScreenSettingMap"]["linux"]
            self.assertFalse(prefs["peerClipboardOn"])
            self.assertTrue(prefs["peerNoticeOn"])
            self.assertEqual((paths.config / "config.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual(paths.arguments(LanInterface("wl0", "192.168.1.2", 24, ssid="中文 Wi-Fi"), "Linux")[1], "192.168.1.2")

    def test_coloros_full_path_file_name_displays_basename(self):
        path = "/storage/emulated/0/Download/OPPO 互联/测试.txt"
        response = {"statusCode": 0, "result": {"data": [{"fileName": path,
            "filePath": path, "fileType": "other", "fileSize": 81}]}}
        self.assertEqual(normalize_file_response(response, "/")[0]["name"], "测试.txt")

    def test_stale_socket_and_connected_json_are_not_a_live_backend(self):
        with tempfile.TemporaryDirectory(prefix="oppo-live-") as temporary:
            root = Path(temporary)
            paths = NativePaths(root / "config", root / "run", root / "downloads", root / "binary", root / "log")
            paths.prepare()
            (paths.runtime / "oplus-connectd-state.json").write_text('{"connected":true}')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(paths.runtime / "oplus-connectd.sock"))
                self.assertFalse(paths.connection_state()["connected"])
                listener.listen()
                self.assertTrue(paths.connection_state()["connected"])
            self.assertFalse(paths.connection_state()["connected"])


if __name__ == "__main__":
    unittest.main()

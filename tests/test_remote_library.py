"""Remote file and SDK transfer interoperability tests using isolated local files."""
import base64
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_control import RemoteSettingsStore
from remote_library import BrowseQueue, RemoteLibrary
from remote_protocol import DesktopMessage, ProtocolError
from remote_sender import RemoteSender
from remote_sdk_backend import SdkReceiverBackend
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_direct import SdkDirectPeers
from remote_sdk_files import RemoteFileReceiver, _wire
from remote_sdk_host import SdkDesktopHost
from remote_sdk_protocol import SdkPeerHello
from remote_session import ReceiverSession
from test_remote_sdk_session import Capture


class ShareTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.temp / "documents"
        self.root.mkdir()
        (self.root / "笔记").mkdir()
        self.text = self.root / "笔记" / "项目.txt"
        self.text.write_text("示例")
        self.library = self.enterContext(RemoteLibrary(str(self.root)))

    def test_no_share_by_default_settings_reject_system_roots(self):
        settings = RemoteSettingsStore(self.temp)
        self.assertFalse(settings.load()["share_directory"])
        with self.assertRaises(ValueError):
            settings.save(share_directory="/")
        with self.assertRaises(ValueError):
            settings.save(share_directory=str(Path.home()))
        self.assertEqual(settings.save(share_directory=str(self.root))["share_directory"], str(self.root))

    def test_replaced_root_requires_a_new_selection(self):
        settings = RemoteSettingsStore(self.temp)
        identity = settings.save(share_directory=str(self.root))["share_identity"]
        self.root.rename(self.temp / "old")
        self.root.mkdir()
        with self.assertRaises(ValueError):
            RemoteLibrary(str(self.root), identity=identity)
        for root in ("//", "/etc", "/proc", "/usr", "/tmp", str(Path.home().parent)):
            with self.assertRaises(ValueError):
                settings.save(share_directory=root)
        self.assertFalse(settings.save(share_directory="")["share_identity"])

    def test_private_paths_cannot_be_exposed_by_sharing_a_parent_or_child(self):
        for key in ("OPPO_CONFIG_DIR", "OPPO_RUNTIME_DIR"):
            reserved = self.temp / "private" / key
            child = reserved / "nested"
            child.mkdir(parents=True)
            with patch.dict(os.environ, {key: str(reserved)}):
                for path in (reserved.parent, reserved, child):
                    with self.subTest(path=path), self.assertRaisesRegex(ValueError, "互联配置"):
                        RemoteLibrary(str(path))
                with RemoteLibrary(str(self.root)) as share:
                    self.assertEqual(share.identity, self.library.identity)

    def test_default_config_stays_private_with_config_override(self):
        with patch("remote_library.PROJECT_ROOT", self.temp), patch.dict(
                os.environ, {"OPPO_CONFIG_DIR": str(self.temp / "other")}):
            with self.assertRaisesRegex(ValueError, "互联配置"):
                RemoteLibrary(str(self.temp / "work"))

    def test_browse_queue_retains_fd_but_never_returns_previous_session_results(self):
        queue = BrowseQueue()
        self.addCleanup(queue.close)
        for n in range(4):
            self.assertTrue(queue.submit("one", self.library, str(n), "4001", {"dirPath": "/Shared"}))
        self.assertFalse(queue.submit("one", self.library, "extra", "4001", {}))
        queue.pending[-1][-1].result(timeout=2)
        self.assertFalse(list(queue.ready("two", self.library)))
        self.assertTrue(queue.submit("two", self.library, "list", "4004", {"keyWord": "项目"}))
        queue.pending[0][-1].result(timeout=2)
        [result] = queue.ready("two", self.library)
        self.assertEqual(result[0:2], ("list", "200"))
        self.assertEqual(result[2][0]["name"], "项目.txt")

    def test_original_list_search_and_image_contract(self):
        self.assertEqual(self.library.request("4001", {"dirPath": "HOME_DIR"})[1][0]["path"], "/THIS_PC")
        self.assertEqual(self.library.request("4001", {"dirPath": "/THIS_PC"})[1][0]["path"], "/Shared")
        self.assertEqual(self.library.request("4001", {"dirPath": "DEFAULT_SAVE_PATH"})[1][0]["path"], "/Shared")
        result = self.library.request("4001", {"dirPath": "/Shared"})[1][0]
        self.assertTrue(result["isDirectory"])
        self.assertEqual(result["name"], "笔记")
        self.assertGreater(result["modificationDate"], 10**12)
        self.assertNotIn(str(self.root), str(result))
        result = self.library.request("4004", {"keyWord": "项目", "pageNum": 1, "pageSize": 1})
        self.assertEqual(result[1][0]["path"], "/Shared/笔记/项目.txt")
        self.assertEqual(self.library.request("4004", {"keyWord": "项目", "pageNum": 2, "pageSize": 1})[1], [])
        self.assertEqual(self.library.request("4001", {"dirPath": "RECENT_USE_DIR"})[1][0]["size"], 6)
        self.assertEqual(self.library.request("4001", {})[0], "80101")
        self.assertEqual(self.library.request("4004", {})[0], "80102")
        self.assertEqual(self.library.request("4002", {})[0], "80107")
        self.assertEqual(self.library.request("4003", {})[0], "80108")
        from PIL import Image
        Image.new("RGB", (320, 128), "navy").save(self.root / "pic.png")
        args = dict(thumbnailPath=["/Shared/pic.png", "/Shared/笔记/项目.txt"], width=48, height=48)
        small = self.library.request("4002", args)[1]
        self.assertEqual(len(small), 2)
        self.assertTrue(base64.b64decode(small[0]["fileData"]).startswith(b"\xff\xd8"))
        self.assertEqual(small[1]["fileData"], "")
        self.assertEqual(self.library.request("4003", args)[1], small[0])

    def test_symlinks_aliases_hidden_files_and_directory_swaps(self):
        external = self.temp / "other"
        external.mkdir()
        secret = external / "secret.txt"
        secret.write_text("private")
        os.link(secret, self.root / "link")
        (self.root / "external").symlink_to(external)
        (self.root / "escape").symlink_to(secret)
        (self.root / ".private").touch()
        os.mkfifo(self.root / "pipe")
        self.assertEqual([e["name"] for e in self.library.listing(dict(dirPath="/Shared"))], ["笔记"])
        for path in ["/Shared/../other/secret.txt", "/Shared/escape", "/Shared/link", "/Shared/.private",
                     "/Shared/external/secret.txt", "/Shared/pipe", "/Shared//escape", str(secret)]:
            with self.subTest(path=path), self.assertRaises((OSError, ValueError)):
                self.library.open_file(path)
        self.root.rename(self.temp / "selected")
        self.root.symlink_to(external)
        with self.library.open_file("/Shared/笔记/项目.txt") as f:
            self.assertEqual(f.read(), "示例".encode())
        with self.assertRaises(OSError):
            RemoteLibrary(str(self.root))

    def test_binding_required_and_file_only_never_starts_capture(self):
        registry = SdkBusinessRegistry()
        backend = SdkReceiverBackend(Capture, downloads=self.temp / "dl")
        backend.direct = SdkDirectPeers(Mock(), registry, Capture)
        backend.library = self.library
        backend.file_only = backend.request_pending = True
        backend.owner = "phone"
        session = ReceiverSession(backend=backend, enabled=True, active=True, owner="phone",
                                  request_id="live", remote_id="pc", peer_name="Phone")
        request = {"command": "4001", "remoteDeviceId": "pc", "body": {"dirPath": "/Shared", "deviceName": "Phone"}}
        self.assertEqual(session.command(request, "list")["clientCode"], "403")
        hosts = []
        for binding in registry.issue("phone", (4, 7), authorized=True):
            host = SdkDesktopHost(registry, str(binding.session_type), Capture(), lambda data: None,
                                  established=True, data_reply=backend._data_reply,
                                  file_receiver_factory=backend.file_receiver_factory)
            host.feed_reliable(SdkPeerHello(binding.name).stream_frame())
            self.addCleanup(host.close)
            backend.direct.peers[binding.session_type] = Mock(desktop=host)
            hosts.append(host)
        self.assertTrue(backend.direct.authorized and backend.can_transfer())
        self.assertFalse(backend.desktop_active)
        enqueue = Mock(return_value=True)
        self.assertIsNone(session.command(request, "queued", enqueue_browse=enqueue))
        enqueue.assert_called_once_with("queued", "4001", request["body"])
        self.assertNotIn("queued", session._recent)
        self.assertIsNone(backend._data_reply(b'{"dateTransEvent":"3001","dateTransType":"queryLockStatus"}'))
        self.assertEqual(session.command(request, "list")["clientCode"], "200")
        session.command({"command": "1003", "body": {"deviceName": "Other"}}, "power")
        self.assertEqual(session.peer_name, "Phone")
        session.command({"command": "1003", "body": {"deviceName": "Other",
                                                       "currentDevice": {"deviceId": "phone"}}}, "rename")
        self.assertEqual(session.peer_name, "Other")
        self.assertEqual(session.command(request, "after-rename")["clientCode"], "200")
        for device in ({}, {"deviceId": "stranger"}, {"deviceId": 0}):
            other = dict(request, body=dict(request["body"], currentDevice=device))
            self.assertNotEqual(session.command(other, "different")["clientCode"], "200")
        self.assertEqual(session.command(dict(request, body=dict(request["body"], deviceName="Other")),
                                         "bad")["clientCode"], "403")
        self.assertNotIn("list", session._recent)
        download = {"dateTransEvent": "5001", "dateTransType": "fileNeg",
                    "dateTransMsgBody": {"download_file_paths": ["/Shared/笔记/项目.txt"]}}
        offer = json.loads(backend._data_reply(json.dumps(download).encode()))
        self.assertEqual(offer["dateTransEvent"], "5002")
        self.assertEqual(offer["dateTransMsgBody"]["totalSize"], 6)
        self.assertFalse(hosts[1].pump())
        decision = dict(dateTransEvent="2002", dateTransType="fileNeg",
                        dateTransMsgBody=dict(taskId=backend.sender.task, isSend=1000))
        backend._data_reply(json.dumps(decision).encode())
        self.assertTrue(hosts[1].pump())
        self.assertEqual(hosts[1].media.capture.started, 0)
        hosts[1].close()
        self.assertFalse(backend.can_transfer())
        self.assertEqual(session.command(request, "list")["clientCode"], "403")


class FileExchangeTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.target = self.temp / "inbox"
        self.source = self.temp / "测试文件.bin"
        self.source.write_bytes(bytes(range(256)) * 733)
        self.allowed = True
        self.sender = RemoteSender(lambda: self.allowed)
        self.addCleanup(self.sender.close)
        self.phone = self.receiver("peer")

    def receiver(self, owner):
        phone = RemoteFileReceiver(self.target, allowed=lambda: True, resume_owner=owner)
        self.addCleanup(phone.close)
        return phone

    def respond(self, code):
        self.sender.decision(dict(isSend=code, taskId=self.sender.task))

    def begin(self):
        offer = json.loads(self.sender.offer([str(self.source)]))
        self.assertEqual(offer["dateTransEvent"], "2001")
        self.assertEqual(offer["dateTransMsgBody"]["totalFiles"], 1)
        self.assertFalse(list(self.sender.pump(10)))
        self.sender.decision(dict(isSend=1000, taskId=self.sender.task + 1))
        self.assertEqual(self.sender.state, "waiting")
        self.respond(1000)
        [request] = self.sender.pump(1)
        [reply] = self.phone.feed(request)
        receipt = DesktopMessage.decode(reply)
        self.sender.receive(receipt.kind, receipt.body)
        return request

    def transfer(self, limit=4):
        for packet in self.sender.pump(limit):
            [wire] = self.phone.feed(packet)
            receipt = DesktopMessage.decode(wire)
            self.sender.receive(receipt.kind, receipt.body)

    def test_full_content_with_pause_and_cumulative_receipts(self):
        self.begin()
        self.transfer(1)
        self.assertEqual(self.sender.ack, 32768)
        self.respond(1004)
        self.assertFalse(list(self.sender.pump(10)))
        self.respond(1003)
        for _ in range(5):
            self.transfer()
        self.assertEqual(self.sender.state, "done")
        self.assertEqual((self.target / self.source.name).read_bytes(), self.source.read_bytes())
        self.assertEqual(self.sender.done, self.source.stat().st_size)

    def test_reconnect_resume_is_scoped_to_owner_name_size_and_fingerprint(self):
        self.begin()
        self.transfer(1)
        self.phone.close()
        self.sender.close()
        self.phone = self.receiver("other")
        self.begin()
        self.assertEqual(self.sender.ack, 0)
        self.phone.close()
        self.sender.close()
        self.phone = self.receiver("peer")
        self.begin()
        self.assertEqual(self.sender.ack, 32768)
        for _ in range(5):
            self.transfer()
        self.assertEqual((self.target / self.source.name).read_bytes(), self.source.read_bytes())

    def test_replacement_of_partial_is_not_unlinked(self):
        self.begin()
        self.transfer(1)
        [part] = self.target.iterdir()
        part.unlink()
        part.write_bytes(b"unrelated")
        with self.assertRaises(ProtocolError):
            for _ in range(5):
                self.transfer()
        self.assertEqual(part.read_bytes(), b"unrelated")
        self.assertFalse((self.target / self.source.name).exists())

    def test_active_partial_cannot_be_reopened_or_cleaned_as_stale(self):
        request = self.begin()
        self.transfer(1)
        [part] = self.target.iterdir()
        os.utime(part, (1, 1))
        other = self.receiver("peer")
        [receipt] = other.feed(request)
        self.assertEqual(struct.unpack_from("<H", DesktopMessage.decode(receipt).body, 14)[0], 0)
        self.assertTrue(part.exists())
        for _ in range(5):
            self.transfer()
        self.assertEqual((self.target / self.source.name).read_bytes(), self.source.read_bytes())

    def test_corruption_after_interruption_prevents_publication(self):
        self.begin()
        self.transfer(1)
        self.phone.close()
        self.sender.close()
        [part] = self.target.iterdir()
        with part.open("r+b") as f:
            f.write(b"wrong")
        self.phone = self.receiver("peer")
        self.begin()
        with self.assertRaises(ProtocolError):
            for _ in range(5):
                self.transfer()
        self.assertFalse(list(self.target.iterdir()))

    def test_invalid_receipt_cancel_rejection_and_disconnect(self):
        self.begin()
        with self.assertRaises(ProtocolError):
            self.sender.receive(3, DesktopMessage.decode(_wire(3, struct.pack("<IHHIQ", self.sender.sender, 1, 0, 0, 3))).body)
        self.sender.cancel()
        [cancel] = self.sender.pump(1)
        self.assertEqual(list(self.phone.feed(cancel)), [])
        self.assertFalse(list(self.target.iterdir()))
        self.sender.offer([str(self.source)])
        self.respond(1001)
        self.assertFalse(self.sender.busy)
        self.begin()
        self.allowed = False
        self.assertFalse(list(self.sender.pump(4)))
        self.assertEqual(self.sender.state, "interrupted")

    def test_empty_file_and_local_change(self):
        self.source.write_bytes(b"")
        self.begin()
        self.assertEqual(self.sender.state, "done")
        self.source.write_bytes(b"new")
        self.begin()
        self.source.write_bytes(b"changed")
        self.assertFalse(list(self.sender.pump(4)))
        self.assertEqual(self.sender.state, "failed")

    def test_large_resume_validation_is_split_between_sdk_ticks(self):
        self.source.write_bytes(b"multi" * 480000)
        self.sender.offer([str(self.source)])
        self.respond(1000)
        self.assertFalse(list(self.sender.pump(1)))
        self.assertFalse(list(self.sender.pump(1)))
        [request] = self.sender.pump(1)
        [reply] = self.phone.feed(request)
        receipt = DesktopMessage.decode(reply)
        self.sender.receive(receipt.kind, receipt.body)
        for _ in range(17):
            self.transfer()
        saved = self.sender.ack
        self.assertGreater(saved, 2 * 1024**2)
        self.phone.close()
        self.phone = self.receiver("peer")
        self.assertFalse(list(self.phone.feed(request)))
        self.assertIsNone(self.phone.resume_pending())
        self.assertIsNone(self.phone.resume_pending())
        response = DesktopMessage.decode(self.phone.resume_pending())
        self.assertEqual(struct.unpack_from("<Q", response.body, 16)[0], saved)

    def test_paused_last_ack_stays_paused_between_files_and_session_reset(self):
        second = self.temp / "second.txt"
        second.write_bytes(b"test")
        self.source.write_bytes(b"small")
        self.sender.offer([str(self.source), str(second)])
        self.respond(1000)
        [request] = self.sender.pump(1)
        [reply] = self.phone.feed(request)
        self.sender.receive(1, DesktopMessage.decode(reply).body)
        [data] = self.sender.pump(1)
        self.respond(1004)
        [reply] = self.phone.feed(data)
        self.sender.receive(3, DesktopMessage.decode(reply).body)
        self.assertEqual(self.sender.state, "paused")
        self.assertFalse(list(self.sender.pump(4)))
        self.respond(1003)
        self.assertTrue(list(self.sender.pump(1)))
        self.sender.close()
        self.assertEqual(self.sender.status(), dict(state="idle", task=0, count=0, size=0, bytes=0, busy=False))


if __name__ == "__main__":
    unittest.main()

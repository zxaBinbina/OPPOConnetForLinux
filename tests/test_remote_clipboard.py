"""No real compositor, devices, cloud, or screen lock are used by these tests."""
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_clipboard import LinuxClipboard, TextClipboard, MAX_TEXT
from remote_desktop_services import DesktopServices, ScreenSaver
from remote_protocol import DesktopMessage, DesktopStream
from remote_sdk_data import desktop_status_reply
from remote_sdk_backend import SdkReceiverBackend
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_direct import SdkDirectPeers
from remote_sdk_handshake import plugin_confirmation
from remote_sdk_host import SdkDesktopHost
from remote_sdk_protocol import SdkPeerHello, SdkPeerPacket, SdkSessionData
from remote_session import ReceiverSession
from test_remote_sdk_session import Capture


def message(kind, *fields, extra=b""):
    return DesktopMessage(7, kind, struct.pack(f"<{len(fields)}I", *fields) + extra)


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.now = 5
        self.clip = TextClipboard(lambda: self.now)
        self.clip.observe("pre-existing")
        self.query = self.clip.pop()

    def test_official_header_and_fragmented_version_exchange(self):
        self.assertEqual(self.query.encode(), bytes.fromhex(
            "10000000 07000000 08000000 04000000 02000000 00000000"))
        reply = message(4, 2, 9).encode()
        stream = DesktopStream()
        self.assertEqual(stream.feed(reply[:14]), [])
        self.clip.receive(stream.feed(reply[14:])[0])
        self.assertEqual(self.clip.pop(), message(5, 2, 9))
        self.clip.observe("中国")
        self.assertEqual(self.clip.pop().encode(), bytes.fromhex(
            "1c000000 07000000 14000000 0b000000 01000000 0d000000 00000000 00000000 00000000"))

    def test_legacy_unicode_and_utf8_both_directions(self):
        self.clip.receive(message(2, 1, 13, 0))
        self.assertIsNone(self.clip.pop())
        self.clip.observe("桌面")
        self.assertEqual(self.clip.pop(), message(1, 1, 13, 0))
        self.clip.receive(message(2, 1, 13, 0))
        data = "桌面\0".encode("utf-16-le")
        self.assertEqual(self.clip.pop(), message(3, 13, len(data), extra=data + bytes(4)))
        self.clip.receive(message(2, 1, 13, 0))
        self.assertIsNone(self.clip.pop())
        self.clip.receive(message(1, 1, 1, 0))
        self.assertEqual(self.clip.pop(), message(2, 1, 1, 0))
        utf = "手机".encode()
        self.clip.receive(message(3, 1, len(utf), extra=utf + bytes(4)))
        self.assertEqual(self.clip.to_write, "手机")

    def test_v2_large_text_multiple_chunks_expiry_and_no_unrequested_write(self):
        self.clip.receive(message(5, 2, 0))
        phone = TextClipboard()
        phone.observe("")
        phone.pop()
        text = "📱\n文件" * 13500
        self.clip.observe(text)
        phone.receive(self.clip.pop())
        self.clip.receive(phone.pop())
        count = 0
        while part := self.clip.pop():
            self.assertLessEqual(len(part.encode()), 65536 + 44)
            phone.receive(DesktopMessage.decode(part.encode()))
            count += 1
        self.assertEqual(count, 3)
        self.assertEqual(phone.to_write, text)
        self.clip.observe("new")
        self.now += 20
        self.clip.receive(message(12, 1, 13, 0))
        self.assertIsNone(self.clip.pop())
        self.clip.receive(message(3, 13, 2, extra=b"X" + bytes(5)))
        self.assertIsNone(self.clip.to_write)

    def test_reject_files_malformed_unicode_and_bad_chunk_offsets(self):
        for unsupported in (message(11, 1, 8, 0, 0, 0), message(1, 1, 15, 0), message(1, 0xffffffff, 13, 0)):
            self.clip.receive(unsupported)
            self.assertIsNone(self.clip.pop())
        for packet in (message(13, 13, 2, 1, 2, 1, 3, extra=b"Z"+bytes(5)),
                       message(13, 13, 2, 1, MAX_TEXT + 2, 0, 2, extra=b"Z"+bytes(5)),
                       message(13, 13, 2, 1, 2, 0, 2, extra=b"\0\xd8"+bytes(4))):
            self.clip.receive(message(11, 1, 13, 0, 0, 0))
            self.assertEqual(self.clip.pop(), message(12, 1, 13, 0))
            self.clip.receive(packet)
            self.assertIsNone(self.clip.to_write)
        self.clip.observe("x" * MAX_TEXT)
        self.assertIsNone(self.clip.pop())

    @patch("remote_clipboard.shutil.which", return_value="/mock")
    def test_clipboard_exclusion_released_on_close(self, which):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        a, b = LinuxClipboard(root), LinuxClipboard(root)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        a.close()
        self.assertTrue(b.acquire())

    def test_file_urls_and_images_are_not_forwarded_as_automatic_plain_text(self):
        reader = LinuxClipboard(Path("/unused"))
        for extra in ("text/uri-list", "application/x-kde-cutselection", "image/png", "x-special/gnome-copied-files"):
            with self.subTest(mime=extra), patch.object(reader, "_read", return_value="text/plain\n" + extra) as read:
                self.assertEqual(reader.read(), "")
                read.assert_called_once()
        with patch.object(reader, "_read", side_effect=["text/plain", "ignored", "text/uri-list"]):
            self.assertIsNone(reader.read())
        with patch.object(reader, "_read", side_effect=["text/plain", "new", "text/plain"]):
            self.assertEqual(reader.read(), "new")


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.now = 5
        self.screen = Mock()
        self.screen.locked.return_value = False
        self.io = Mock()
        self.io.read.return_value = "before"
        self.services = DesktopServices(screen=self.screen, clipboard=self.io, clock=lambda: self.now,
                                        unlock_prompt=True, lock_after_end=True)
        self.addCleanup(self.services.close)
        self.services.set_control(True)

    def sample(self):
        self.now += 1
        self.services.tick()
        self.services.pending.result(timeout=2)
        self.services.tick()

    def test_only_new_text_no_echo_and_lock_or_permission_changes_reseed(self):
        self.sample()
        self.assertEqual(self.services.protocol.pop().kind, 4)
        self.assertFalse(json.loads(self.services.changed_report())["dateTransMsgBody"]["isLocked"])
        self.assertIsNone(self.services.changed_report())
        self.services.receive(message(1, 1, 13, 0))
        self.assertEqual(self.services.protocol.pop().kind, 2)
        self.services.receive(message(3, 13, 2, extra=b"X" + bytes(5)))
        self.sample()
        self.io.write.assert_called_once_with("X")
        self.io.read.return_value = "X"
        self.sample()
        self.assertIsNone(self.services.protocol.pop())
        self.io.read.return_value = "local copy"
        self.sample()
        self.assertEqual(self.services.protocol.pop().kind, 1)
        self.screen.locked.return_value = True
        self.sample()
        self.assertTrue(json.loads(self.services.changed_report())["dateTransMsgBody"]["isLocked"])
        self.services.receive(message(2, 1, 13, 0))
        self.assertIsNone(self.services.protocol.pop())
        self.screen.locked.return_value = None
        self.sample()
        self.assertIsNone(self.services.status())
        self.screen.locked.return_value = False
        self.services.set_control(False)
        self.sample()
        self.io.read.return_value = "private during view"
        self.services.set_control(True)
        self.sample()
        self.assertEqual(self.services.protocol.pop().kind, 4)
        self.assertIsNone(self.services.protocol.pop())

    def test_data_and_cloud_queries_no_credential_reuse_or_successful_login(self):
        self.screen.locked.return_value = True
        self.sample()
        request = {"dateTransEvent": "3001", "dateTransType": "quickLogin",
                   "messageId": "request", "dateTransMsgBody": {"quickLoginResult": "do-not-store"}}
        response = desktop_status_reply(json.dumps(request).encode(), screen_locked=self.services.status,
                                        request_prompt=self.services.request_prompt)
        self.assertNotIn(b"do-not-store", response)
        self.assertEqual(json.loads(response)["dateTransMsgBody"]["result"], "failed")
        self.sample()
        self.screen.call.assert_called_once_with("SimulateUserActivity")
        backend = Mock(services=self.services, desktop_active=True)
        session = ReceiverSession(backend=backend, enabled=True, active=True, owner="phone",
                                  request_id="live", remote_id="pc", peer_name="Phone")
        cmd = {"command": "queryLockStatus", "remoteDeviceId": "pc",
               "body": {"currentDevice": {"deviceId": "phone"}}}
        self.assertTrue(json.loads(session.command(cmd, "one")["body"])["isLocked"])
        cmd["command"] = "quickLogin"
        cmd["body"]["password"] = "do-not-store"
        self.assertEqual(session.command(cmd, "two")["clientCode"], "60007")
        self.assertEqual(session._recent, {})
        cmd["body"]["currentDevice"] = {}
        self.assertEqual(session.command(cmd, "three")["clientCode"], "403")
        self.services.close()
        self.screen.call.assert_called_with("Lock")
        self.io.read.assert_not_called()

    def test_host_binding_control_and_stop(self):
        registry = SdkBusinessRegistry()
        backend = SdkReceiverBackend(Capture)
        backend.owner, backend.request_pending = "phone", True
        backend.services_factory = lambda: self.services
        backend.direct = SdkDirectPeers(Mock(), registry, Capture)
        binding, = registry.issue("phone", (0,), authorized=True)
        host = SdkDesktopHost(registry, "transport", Capture(), lambda data: None, established=True)
        self.addCleanup(host.close)
        backend.direct.peers[0] = Mock(desktop=host)
        host.feed_reliable(SdkPeerHello(binding.name).stream_frame())
        backend._desktop_updates()
        self.assertIsNone(backend.services)
        host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).stream_frame())
        backend._desktop_updates()
        self.services.pending.result(timeout=2)
        backend._desktop_updates()
        self.assertIs(host.desktop_services, self.services)
        self.assertEqual(self.services.protocol.pop().kind, 4)
        for seq, event in enumerate((message(1, 1, 13, 0), DesktopMessage(1, 28, b"\0\1\0\0"),
                                     message(1, 1, 13, 0)), 2):
            payload = SdkSessionData(event.encode()).message().encode()
            host.feed_reliable(SdkPeerPacket(0, 0, payload, seq).stream_frame())
            if seq == 2:
                self.assertEqual(self.services.protocol.pop().kind, 2)
        self.assertIsNone(self.services.protocol.pop())
        self.assertFalse(self.services.control)
        host.close()
        backend._desktop_updates()
        self.assertIsNone(backend.services)
        self.screen.call.assert_called_once_with("Lock")

    def test_no_control_no_screen_action_or_clipboard_read(self):
        with patch("remote_desktop_services.subprocess.run") as run:
            run.return_value.stdout = b"b false"
            self.assertFalse(ScreenSaver().locked())
            self.assertIn("GetActive", run.call_args.args[0])
            with self.assertRaises(ValueError):
                ScreenSaver().call("Unlock")
        screen, io = Mock(), Mock()
        screen.locked.return_value = True
        services = DesktopServices(clipboard=io, screen=screen, lock_after_end=True)
        services.tick()
        services.pending.result(timeout=2)
        services.tick()
        services.request_prompt()
        services.close()
        io.read.assert_not_called()
        screen.call.assert_not_called()
        self.assertIsNone(desktop_status_reply(
            b'{"dateTransEvent":"3001","dateTransType":"quickLogin"}', screen_locked=None))
        self.assertIsNone(desktop_status_reply(
            b'{"dateTransEvent":"3001","dateTransType":"queryLockStatus"}'))


if __name__ == "__main__":
    unittest.main()

"""File controls across the Qt/worker boundary without a desktop or network."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths
from remote_worker import Worker
from remote_sdk_files import file_identity
from test_remote_sdk_files import offer, chunk


class WorkerFileTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = NativePaths(*(root / item for item in ("config", "run", "dl", "bin", "log")))
        self.paths.prepare()
        with patch("remote_worker.MonitorAudio.available", return_value=False):
            self.worker = Worker(self.paths)
        self.addCleanup(self.worker.browsing.close)
        self.assertIsNone(self.worker.prepare())  # Remote access off by default.
        sdk = self.worker.sdk
        self.addCleanup(sdk.close)
        self.worker.session = "session"
        self.worker.receiver.enabled = True
        self.worker.receiver.active = True
        self.worker.receiver.peer_name = "模拟手机"
        sdk.request_pending = True
        sdk.owner = "phone"
        sdk.direct = Mock(active=True)
        self.incoming = sdk.file_receiver_factory()
        self.addCleanup(self.incoming.close)
        self.channels = {4: Mock(pending={}, max_pending=128), 7: Mock(file_receiver=self.incoming)}
        sdk._business = self.channels.get
        self.out = self.enterContext(redirect_stdout(io.StringIO()))

    def test_only_new_file_channels_resolve_an_updated_receive_folder(self):
        folder = self.paths.config.parent / "inbox"
        folder.mkdir()
        self.paths.with_downloads(folder)
        self.assertEqual(self.incoming.directory, self.paths.downloads)
        next_receiver = self.worker.sdk.file_receiver_factory()
        self.addCleanup(next_receiver.close)
        self.assertEqual(next_receiver.directory, folder)

    def test_stdin_controls_match_session_and_batch_in_both_directions(self):
        sdk = self.worker.sdk
        local = self.paths.downloads / "仅本地.txt"
        local.parent.mkdir(exist_ok=True)
        local.write_text("document")
        self.incoming.begin(118, 1, 4096)
        incoming = self.incoming.status()
        self.worker.actions.put(dict(action="send_files", files=[str(local)], session="session"))
        self.assertEqual(self.worker.action(), "file")
        self.assertTrue(sdk.sender.busy)
        task = sdk.sender.task
        self.worker.publish("active")
        data = json.loads(self.out.getvalue())
        self.assertEqual(data["incoming"]["token"], incoming["token"])
        self.assertEqual(data["transfer"]["task"], task)
        self.assertNotIn(str(local), self.out.getvalue())
        self.assertEqual((self.paths.runtime / "oplus-connectd-remote.json").stat().st_mode & 0o777, 0o600)
        actions = [
            dict(action="cancel_send", task=task, session="old"),
            dict(action="cancel_send", task=task + 1, session="session"),
            dict(action="cancel_receive", token=incoming["token"], session="old"),
            dict(action="cancel_receive", token="expired", session="session"),
            dict(action="cancel_receive", token=incoming["token"], session="session"),
            dict(action="cancel_send", task=task, session="session"),
        ]
        with patch("sys.stdin", io.StringIO("".join(json.dumps(a) + "\n" for a in actions))):
            self.worker.stdin_reader()
        for _ in range(4):
            self.worker.action()
            self.assertTrue(sdk.sender.busy)
            self.assertTrue(self.incoming.status()["busy"])
        self.worker.action()
        self.assertFalse(self.incoming.status()["busy"])
        self.assertTrue(sdk.sender.busy)
        self.worker.action()
        self.assertEqual(sdk.sender.state, "cancelled")

    def test_no_new_files_after_authentication_ends(self):
        self.worker.sdk.request_pending = False
        self.worker.sdk.direct.active = False
        self.worker.actions.put(dict(action="send_files", files=["/example"], session="session"))
        with patch.object(self.worker.sdk, "offer_files") as offer:
            self.worker.action()
            offer.assert_not_called()
        self.assertEqual(self.worker.sdk.incoming_status(), {})
        self.assertEqual(json.loads(self.out.getvalue())["event"], "message")

    def enable_clipboard(self):
        sdk = self.worker.sdk
        sdk.services = Mock(control=True)
        sdk.services.status.return_value = False
        sdk.services.protocol.interval = "new"
        sdk.services.protocol.enabled = True
        self.assertEqual(sdk.clipboard_interval(), "new")
        return sdk

    def test_clipboard_offers_require_unchanged_source_and_uninterrupted_control(self):
        sdk = self.enable_clipboard()
        local = self.paths.downloads / "clipboard.txt"
        local.parent.mkdir(exist_ok=True)
        local.write_text("one")
        action = dict(action="send_clipboard", files=[str(local)], session="session", interval="new",
                      identities=[file_identity(local.stat())])
        for key, value in (("control", False), ("control", True)):
            setattr(sdk.services, key, value)
            if value:
                sdk.services.status.return_value = True
            self.worker.actions.put(action)
            self.worker.action()
            self.assertFalse(sdk.sender.busy)
        sdk.services.status.return_value = False
        self.worker.actions.put(action | dict(interval="old"))
        self.worker.action()
        self.assertFalse(sdk.sender.busy)
        local.write_text("modified")
        self.worker.actions.put(action)
        self.worker.action()
        self.assertFalse(sdk.sender.busy)
        self.worker.actions.put(action | dict(identities=[file_identity(local.stat())]))
        self.worker.action()
        self.assertTrue(sdk.sender.busy)
        self.assertNotIn(str(local), self.out.getvalue())
        sdk.services.control = False
        self.assertFalse(list(sdk.sender.pump(1)))
        self.assertFalse(sdk.sender.busy)
        self.assertEqual(sdk.sender.state, "interrupted")
        self.assertFalse(sdk.sender.guard)

    def test_received_paths_only_to_live_copy_command_not_persisted(self):
        sdk = self.enable_clipboard()
        self.incoming.begin(118, 1, 4)
        list(self.incoming.feed(offer(77, "本地样本.txt", 4)))
        token = self.incoming.status()["token"]
        request = dict(action="copy_received", token=token, session="session", interval="new")
        self.worker.actions.put(request)
        self.worker.action()
        list(self.incoming.feed(chunk(1, 77, b"test")))
        self.worker.publish("active")
        self.assertNotIn("本地样本", self.out.getvalue())
        self.assertNotIn("本地样本", (self.paths.runtime / "oplus-connectd-remote.json").read_text())
        self.worker.actions.put(request)
        self.worker.action()
        reply = json.loads(self.out.getvalue().splitlines()[-1])
        saved = self.paths.downloads / "本地样本.txt"
        self.assertEqual(reply["files"], [dict(path=str(saved), identity=file_identity(saved.stat()))])
        self.incoming.begin(119, 1, 20)
        self.worker.actions.put(request)
        self.worker.action()
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["event"], "message")
        sdk.file_only = True
        self.assertEqual(sdk.clipboard_interval(), "")

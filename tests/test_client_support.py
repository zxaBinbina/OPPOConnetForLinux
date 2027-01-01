from io import BytesIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from PySide6.QtCore import QObject, Signal

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from client_support import ClientSupport, REPOSITORY, check_updates, feed
from native_backend import NativePaths


def atom(*rows):
    return BytesIO(('<feed xmlns="http://www.w3.org/2005/Atom">' +
                    "".join(f"<entry>{r}</entry>" for r in rows) + "</feed>").encode())


class SupportTests(unittest.TestCase):
    def test_latest_stable_release_is_restricted_to_project(self):
        tags = ("v0.2.0", "v10.0.1", "0.9.0", "v19.0.0-rc1", "22.0.0?redirect")
        entries = atom(*[f'<link href="{REPOSITORY}/releases/tag/{tag}"/>' for tag in tags],
                       '<link href="https://example.com/releases/tag/v20.0.0"/>')
        with patch("client_support.urlopen", return_value=entries):
            message, url, _ = check_updates()
        self.assertIn("发现新版本", message)
        self.assertEqual(url, REPOSITORY + "/releases/tag/v10.0.1")

    def test_no_release_commit_history_and_invalid_feeds(self):
        head, old = "a" * 40, "b" * 40
        for local, ancestor, status in [(head, None, "一致"), ("c" * 40, "", "包含"), (old, None, "有新提交")]:
            history = atom(*[f"<id>tag:github/commit/{key}</id>" for key in (head, old)])
            with patch("client_support.urlopen", side_effect=[atom(), history]), \
                    patch("client_support.local_git", side_effect=[local, ancestor]):
                message, url, _ = check_updates()
                self.assertIn(status, message)
                self.assertEqual(url, REPOSITORY + "/commit/" + head)
        for bad in [b'<!DOCTYPE feed><feed/>', b'<html/>', b'a' * 1048577]:
            with patch("client_support.urlopen", return_value=BytesIO(bad)), self.assertRaises(ValueError):
                feed("releases")
        with patch("client_support.urlopen", side_effect=[OSError(), atom("<id>../other</id>")]), self.assertRaises(ValueError):
            check_updates()

    def test_opt_in_counts_are_local_selectable_and_removable(self):
        class Owner(QObject):
            toast = Signal(str)
            attach = False
        owner = Owner()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner.paths = NativePaths(*(root / k for k in ("config", "run", "dl", "bin", "log")))
        owner.paths.prepare()
        support = ClientSupport(owner)
        with patch("client_support.QDesktopServices.openUrl", return_value=True) as browser, \
                patch("client_support.urlopen") as network:
            support.record("connected")
            self.assertFalse(support._file.exists())
            support.enableCounts(True)
            support.record("connected")
            owner.attach = True
            support.record("connected")
            self.assertIn("设备连接 1 次", ClientSupport(owner).summary)
            self.assertEqual(support._file.stat().st_mode & 0o777, 0o600)
            self.assertFalse(support.feedback("", "test", False))
            self.assertFalse(support.feedback("test", "x" * 601, False))
            support.open("https://example.org")
            browser.assert_not_called()
            for include in (True, False):
                self.assertTrue(support.feedback("问题 ?", "你好 &title=foo +", include))
                url = bytes(browser.call_args.args[0].toEncoded()).decode()
                self.assertTrue(url.startswith(REPOSITORY + "/issues/new?"))
                params = parse_qs(urlsplit(url).query)
                self.assertEqual(params["title"], ["问题 ?"])
                self.assertIn("你好 &title=foo +", params["body"][0])
                self.assertEqual("本地统计" in params["body"][0], include)
                self.assertNotIn(str(root), params["body"][0])
            network.assert_not_called()
            support.enableCounts(False)
            self.assertFalse(support._file.exists())
            self.assertFalse(support.summary)

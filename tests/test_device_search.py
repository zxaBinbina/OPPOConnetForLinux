from pathlib import Path
import json
import os
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtCore import QObject

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from oppo_account import AccountSessionStore
from device_search import local_search
from search_filters import cutoff, phone_indices
from search_history import OFF, SAVED, SESSION, SearchHistory


class SearchFilterTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stop = threading.Event()

    def test_local_limit_applies_after_filter_and_global_order(self):
        root = self.directory
        for i in range(501):
            (root / f"样本 {i}.txt").touch()
        (root / "照片").mkdir()
        target = root / "照片" / "样本 ６.JPG"
        target.write_bytes(b"newest")
        os.utime(target, (2100000000, 2100000000))
        rows, hint = local_search([root], "样本", self.stop)
        self.assertIn("502", hint)
        self.assertEqual(len(rows), 500)
        self.assertEqual(rows[0]["path"], str(target))
        rows, hint = local_search([root], "样本", self.stop, kind=3)
        self.assertEqual(len(rows), 1)
        self.assertEqual(hint, "找到 1 项")
        rows, _ = local_search([root, target.parent], "样本 6.jpg", self.stop, order=2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["size"], 6)
        rows, _ = local_search([root], "样本", self.stop, limit=1, order=1)
        self.assertEqual(rows[0]["name"], "样本 0.txt")
        self.stop.set()
        self.assertEqual(local_search([root], "样本", self.stop), ([], ""))

    def test_local_periods_and_folder_visibility(self):
        root = self.directory
        (root / "test.txt").touch()
        os.utime(root / "test.txt", (1000000, 1000000))
        (root / ".data").mkdir()
        (root / ".data" / "test").touch()
        (root / "test.mp4").mkdir()
        (root / "test-link").symlink_to(root / ".data", target_is_directory=True)
        with patch("search_filters.time.time", return_value=1000000 + 8 * 86400):
            self.assertEqual(cutoff(3), 1000000 - 174.5 * 86400)
            self.assertEqual(cutoff(0), 0)
            for kind, period, count in [(0, 0, 2), (1, 1, 1), (4, 0, 0), (2, 1, 0), (2, 2, 1)]:
                rows, _ = local_search([root], "test", self.stop, kind=kind, period=period)
                self.assertEqual(len(rows), count)

    def test_phone_filter_order_keeps_original_action_indices(self):
        rows = [dict(name="Ｂ.txt", path="/b", is_dir=False, searchSource=1, size=7),
                dict(name="A.jpg", path="/a", is_dir=False, searchSource=3, size=12, mtime=1800000000),
                dict(name="C.pdf", path="/c", is_dir=False, searchSource=2, size=1)]
        self.assertEqual(phone_indices(rows, "b", 0, 0, 0, 0), [0])
        self.assertEqual(phone_indices(rows, "", 0, 0, 2, 0), [1, 2])
        self.assertEqual(phone_indices(rows, "", 0, 0, 1, 3), [1, 0])
        self.assertEqual(phone_indices(rows, "", 2, 0, 0, 2), [0, 2])
        with patch("search_filters.time.time", return_value=1800000042):
            self.assertEqual(phone_indices(rows, "", 0, 1, 0, 0), [1])


class SearchHistoryTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.config = Path(root)
        self.ui = QObject()
        self.ui.paths = SimpleNamespace(config=self.config)
        self.ui.account_store = AccountSessionStore(self.config)
        self.ui.toast = Mock()
        self.history = SearchHistory(self.ui)

    def test_session_default_and_private_limited_history(self):
        history = self.history
        for i in range(16):
            history.record(f"项目 {i}")
        for invalid in ["", "  ", "\udcff", "超" * 201, "x\ny", "abc\0def"]:
            history.record(invalid)
        history.record(" 项目 11 ")
        self.assertEqual(history.recent[0], "项目 11")
        self.assertEqual(len(history.recent), len(set(history.recent)))
        self.assertEqual(len(history.recent), 10)
        self.assertFalse(SearchHistory(self.ui).recent)
        self.assertFalse(list(self.config.iterdir()))
        history.setMode(SAVED)
        path, = self.config.iterdir()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(SearchHistory(self.ui).recent, history.recent)
        history.forget("项目 11")
        self.assertNotIn("项目 11", SearchHistory(self.ui).recent)
        history.clear()
        self.assertEqual(SearchHistory(self.ui).recent, [])
        history.record("未登录")
        history.setMode(SESSION)
        self.assertFalse(path.exists())
        self.assertEqual(history.recent, ["未登录"])

    def test_scope_rechecked_on_action_and_switch(self):
        history = self.history
        first = dict(user=dict(ssoId="private-id"), token="private-token")
        self.ui.account_store.save_session(first)
        history.record("先前输入")
        self.assertEqual(history.recent, [])
        history.setMode(SAVED)
        history.record("单独保存")
        path, = self.config.glob("search-history-*")
        self.assertNotIn("private", path.name + path.read_text())
        second = dict(user=dict(ssoId="other"), token="test")
        self.ui.account_store.save_session(second)
        history.clear()
        self.assertFalse(history.recent)
        self.assertEqual(history.mode, SESSION)
        history.setMode(OFF)
        history.record("禁止保存")
        self.assertEqual(SearchHistory(self.ui).mode, OFF)
        self.assertFalse(SearchHistory(self.ui).recent)
        self.ui.account_store.save_session({**first, "token": "renewed"})
        history.check_account(self.ui.account_store.load_session())
        self.assertEqual(history.recent, ["单独保存"])
        history.setMode(OFF)
        self.assertEqual(json.loads(path.read_text()), {"mode": "off"})

    def test_temporary_login_and_write_failure(self):
        for token in ("one", "two"):
            self.ui.account_store.save_session(dict(token=token))
            self.history.check_account(self.ui.account_store.load_session())
            self.assertFalse(self.history.recent)
            self.history.record("敏感内容")
            self.history.setMode(SAVED)
            self.assertEqual(self.history.mode, SESSION)
            self.assertFalse(list(self.config.glob("search-history-*")))
        self.ui.account_store.clear_session()
        self.history.check_account(None)
        self.history.setMode(SAVED)
        self.history.record("文件")
        with patch("search_history.save_private_json", side_effect=PermissionError):
            self.history.clear()
        self.assertEqual(self.history.recent, ["文件"])
        self.ui.toast.emit.assert_called()

    def test_unsafe_files_are_skipped(self):
        target = self.config / "target"
        target.write_text('{"mode":"saved", "terms":["x"]}')
        target.chmod(0o600)
        path = self.config / "search-history-local.json"
        path.symlink_to(target)
        self.assertFalse(SearchHistory(self.ui).recent)
        path.unlink()
        path.write_text(target.read_text())
        path.chmod(0o644)
        self.assertFalse(SearchHistory(self.ui).recent)
        path.chmod(0o600)
        path.write_text("[" * 1500)
        self.assertFalse(SearchHistory(self.ui).recent)

from pathlib import Path
import json
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtCore import QObject

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from oppo_account import AccountSessionStore
from search_history import OFF, SAVED, SESSION, SearchHistory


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

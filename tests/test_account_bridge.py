from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from account_bridge import AccountBridge
from oppo_account import AccountSessionStore


class AccountBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["account-tests", "-platform", "offscreen"])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = AccountSessionStore(Path(self.temporary.name))
        self.changed = []
        self.bridge = AccountBridge(self.store, lambda: self.changed.append(self.store.load_session()))

    def tearDown(self):
        self.bridge.close()
        self.bridge._executor.shutdown(wait=True, cancel_futures=True)
        self.temporary.cleanup()

    def wait_until(self, predicate):
        deadline = time.monotonic() + 2
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(predicate())

    def test_exchange_runs_off_the_gui_thread_and_publishes_one_shared_session(self):
        release = threading.Event()
        started = threading.Event()
        def exchange(code, country):
            started.set()
            release.wait(2)
            return {"token": "token", "expirationDate": 9999999999, "user": {"userName": "测试账号"}}
        with patch("account_bridge.exchange_code", side_effect=exchange):
            self.assertTrue(self.bridge.complete_code("code", "CN"))
            self.assertTrue(started.wait(1))
            self.assertTrue(self.bridge.busy)
            self.assertIsNone(self.store.load_session())
            self.assertFalse(self.bridge.complete_code("duplicate", "CN"))
            release.set()
            self.wait_until(lambda: not self.bridge.busy)
        self.assertEqual(self.store.display_name(), "测试账号")
        self.assertEqual(self.bridge.current_token(), "token")
        self.assertEqual(len(self.changed), 1)

    def test_logout_prevents_pending_exchange_from_restoring_the_account(self):
        release = threading.Event()
        started = threading.Event()
        finished = threading.Event()
        def exchange(*_):
            started.set()
            release.wait(2)
            finished.set()
            return {"token": "late-token", "expirationDate": 9999999999}
        with patch("account_bridge.exchange_code", side_effect=exchange):
            self.bridge.complete_code("code")
            self.assertTrue(started.wait(1))
            self.bridge.logout()
            release.set()
            self.assertTrue(finished.wait(1))
            self.app.processEvents()
            self.assertIsNone(self.store.load_session())
            self.assertFalse(self.bridge.busy)

    def test_expired_token_is_not_returned_while_background_renewal_is_pending(self):
        self.store.save_session({"token": "expired", "expirationDate": 1})
        release = threading.Event()
        def renew(_):
            release.wait(2)
            return {"token": "renewed", "expirationDate": 9999999999}
        with patch("account_bridge.renew_token", side_effect=renew):
            self.assertEqual(self.bridge.current_token(), "")
            self.assertTrue(self.bridge.busy)
            release.set()
            self.wait_until(lambda: not self.bridge.busy)
        self.assertEqual(self.bridge.current_token(), "renewed")

    def test_logout_clears_shared_session_before_server_logout_finishes(self):
        self.store.save_session({"token": "token", "expirationDate": 9999999999})
        release = threading.Event()
        started = threading.Event()
        tokens = []
        self.bridge.tokenUpdated.connect(tokens.append)
        def logout(_):
            started.set()
            release.wait(2)
        with patch("account_bridge.logout_token", side_effect=logout):
            self.bridge.logout()
            self.assertTrue(started.wait(1))
            self.assertIsNone(self.store.load_session())
            self.assertEqual(tokens, [""])
            self.assertEqual(self.changed, [None])
            release.set()


if __name__ == "__main__":
    unittest.main()

"""Qt chat with synthetic turns, isolated accounts and explicit local action approval."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistant_controller import Assistant
from assistant_models import LOCAL, NEXT, Client
from native_backend import NativePaths
from oppo_account import AccountSessionStore


class Ui(QObject):
    toast = Signal(str)


def tool(name, **args):
    return dict(id="tool-" + name, name=name, arguments=json.dumps(args))


class Controller(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["assistant", "-platform", "offscreen"])

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ui = Ui()
        self.ui.paths = NativePaths(*(root / k for k in ("config", "run", "dl", "bin", "log")))
        self.ui.paths.prepare()
        self.ui.account_store = AccountSessionStore(self.ui.paths.config)
        self.ui.copy, self.ui.uploadTo = MagicMock(), MagicMock()
        self.session = dict(countryCode="CN", user=dict(ssoId="test"),
                            token="mock-account", expirationDate=time.time() + 600)
        self.chat = Assistant(self.ui, None)
        self.addCleanup(self.chat.shutdown)
        self.post = self.enterContext(patch.object(self.chat.transport, "submit"))
        self.enterContext(patch("assistant_controller.official_client",
                                return_value=Client("example", (("a", "first"), ("b", "second")))))
        self.assertTrue(self.chat.activate(LOCAL))

    def configure(self):
        self.assertTrue(self.chat.configure("", "本地接口", "http://127.0.0.1:1234/v1", "mock", "testmodelkey"))

    def wait(self, condition):
        for _ in range(250):
            QTest.qWait(10)
            if condition():
                return
        self.fail("file worker did not complete")

    def reply(self, text, calls=None):
        self.chat.transport.chunk.emit(self.chat.turn, text)
        self.chat.transport.completed.emit(self.chat.turn, 10, calls or [])

    def test_explicit_official_check_and_switch_invalidates_old_approval(self):
        c = self.chat
        self.assertTrue(c.activate(NEXT))
        self.assertFalse(c.models)
        c.check()
        self.post.assert_not_called()
        self.ui.account_store.save_session(self.session)
        c.check_account(self.session)
        c.activate(NEXT)
        self.assertFalse(c.send("without permission"))
        self.post.assert_not_called()
        c.check()
        self.assertTrue(self.post.call_args.args[1].check)
        c.transport.completed.emit(c.turn, 0, [])
        self.assertTrue(c.allowed)
        self.assertEqual(c.selected, "a")
        self.assertTrue(c.send("提问"))
        self.assertEqual(self.post.call_args.args[1].headers["X-Account-Token"], "mock-account")
        tag = c.turn
        self.assertFalse(c.activate(LOCAL))
        self.assertFalse(c.select("b"))
        c.stop()
        c.transport.chunk.emit(tag, "late")
        c.transport.completed.emit(tag, 5, [])
        self.assertNotIn("late", repr(c.messages))
        self.assertTrue(c.select("b"))
        self.assertFalse(c.messages)
        self.assertTrue(c.send("另一条消息"))
        self.reply("回答")
        self.assertEqual(c.tokens, 10)
        self.assertEqual(len(c.history), 2)
        self.ui.account_store.clear_session()
        c.check_account(None)
        self.assertFalse(c.allowed or c.messages or c.history or c.models)
        c.activate(LOCAL)
        self.assertFalse(c.history)

    def test_custom_secrets_not_stored_and_stale_account_cannot_reply_or_send(self):
        c = self.chat
        self.configure()
        self.assertTrue(c.send("测试问题"))
        self.assertEqual(self.post.call_args.args[1].headers["Authorization"], "Bearer testmodelkey")
        self.reply("测试答案")
        self.assertFalse(c.configure(c.selected, "修改", "https://example.org", "mock", ""))
        for path in self.ui.paths.config.rglob("*.json"):
            self.assertNotIn("testmodelkey", path.read_text())
        c.messageAction(1, "copy")
        self.ui.copy.assert_called_once_with("测试答案")
        self.ui.account_store.save_session(self.session)
        self.assertFalse(c.send("old"))
        self.assertFalse(c.messages or c.models)
        self.post.assert_called_once()

    def test_attachment_turn_history_and_rename_delete(self):
        c = self.chat
        self.configure()
        file = self.ui.paths.config / "sample.md"
        file.write_text("附件内容原文")
        c.attach([QUrl.fromLocalFile(str(file))])
        self.wait(lambda: not c.busy)
        self.assertEqual(c.attachments[0]["name"], file.name)
        self.post.assert_not_called()
        self.assertTrue(c.send("请总结"))
        self.assertIn("附件内容原文", self.post.call_args.args[1].body.decode())
        self.reply("摘要")
        self.assertFalse(c.attachments)
        self.assertTrue(c.send("再来一次"))
        request = self.post.call_args.args[1].body.decode()
        self.assertIn("摘要", request)
        self.assertNotIn("附件内容原文", request)
        self.reply("第二次")
        path = next(self.ui.paths.config.rglob("chat-*.json"))
        self.assertNotIn("附件内容原文", path.read_text())
        key = c.current
        c.rename(key, "对话二")
        c.create()
        self.assertFalse(c.messages)
        c.filter("摘要")
        self.assertEqual(c.history[0]["title"], "对话二")
        c.open(key)
        self.assertEqual(c.tokens, 20)
        c.delete(key)
        self.assertFalse(c.history or c.messages)
        self.assertFalse(path.exists())

    def test_pins_survive_reopening_and_failed_writes_restore_prior_title_and_order(self):
        c = self.chat
        self.configure()
        self.assertTrue(c.send("早先的对话"))
        self.reply("答复")
        old = c.current
        c.create()
        QTest.qWait(10)
        self.assertTrue(c.send("新对话"))
        self.reply("新答复")
        self.assertEqual(c.history[0]["id"], c.current)
        c.pin(old)
        self.assertTrue(c.history[0]["pinned"])
        self.assertEqual(c.history[0]["id"], old)
        with patch.object(c._archive, "save", side_effect=OSError):
            c.pin(old)
            c.rename(old, "错误")
            self.assertEqual(c.history[0]["title"], "早先的对话")
        fresh = Assistant(self.ui, None)
        self.addCleanup(fresh.shutdown)
        self.assertTrue(fresh.activate(LOCAL))
        self.wait(lambda: not fresh.busy)
        self.assertEqual(fresh.history, c.history)
        fresh.pin(old)
        self.assertEqual(fresh.history[0]["id"], c.current)

    def test_queue_preserves_order_only_in_memory_and_keeps_each_attachment_separate(self):
        c = self.chat
        self.configure()
        self.assertFalse(c.enqueue("不能排队"))
        self.assertTrue(c.send("第一轮"))
        turn = c.turn
        file = self.ui.paths.config / "sample.md"
        file.write_text("排队的附件原文")
        c.attach([QUrl.fromLocalFile(str(file))])
        self.assertTrue(c.preparing)
        self.wait(lambda: not c.preparing)
        self.assertEqual(turn, c.turn)
        self.assertTrue(c.enqueue("第二轮"))
        self.assertTrue(c.enqueue("移除的内容"))
        self.assertTrue(c.enqueue("第三轮"))
        self.assertFalse(c.attachments)
        self.assertEqual(c.queue[0]["files"], [file.name])
        c.unqueue(c.queue[1]["key"])
        saved = next(self.ui.paths.config.rglob("chat-*.json"))
        self.assertNotIn("第二轮", saved.read_text())
        file.write_text("不应随第二轮发送")
        self.reply("第一条回复")
        self.assertEqual(len(c.queue), 1)
        self.assertNotEqual(turn, c.turn)
        payload = self.post.call_args.args[1].body.decode()
        self.assertIn("第一条回复", payload)
        self.assertIn("排队的附件原文", payload)
        self.assertNotIn("不应随第二轮发送", payload)
        self.assertNotIn("第三轮", payload)
        c.transport.completed.emit(turn, 10, [])
        self.assertEqual(len(c.queue), 1)
        self.reply("第二条回复")
        payload = self.post.call_args.args[1].body.decode()
        self.assertNotIn("排队的附件原文", payload)
        self.assertIn("第三轮", payload)
        self.reply("结束")
        self.assertFalse(c.queue or c.busy)
        self.assertEqual(self.post.call_count, 3)
        self.assertNotIn("移除的内容", saved.read_text())
        self.assertNotIn("排队的附件原文", saved.read_text())

    def test_queue_waits_for_tool_decision_and_is_cancelled_on_stop_failure_and_account_change(self):
        c = self.chat
        self.configure()
        c.enableTools(True)
        self.assertTrue(c.send("第一轮"))
        self.assertTrue(c.enqueue("排队"))
        self.reply("", [tool("ask_user", question="确认？")])
        self.assertFalse(c.canQueue)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(len(c.queue), 1)
        c.decide(c.turn, False, "")
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(len(c.queue), 1)
        c.stop()
        self.assertFalse(c.queue or c.busy)
        c.send("重新发送")
        for n in range(8):
            self.assertTrue(c.enqueue(str(n)))
        self.assertFalse(c.enqueue("已经满了"))
        c.transport.failed.emit(c.turn, "模拟断线")
        self.assertFalse(c.queue or c.busy)
        c.send("其他对话")
        self.assertTrue(c.enqueue("不能发给另一账号"))
        self.ui.account_store.save_session(self.session)
        self.reply("迟来的回复")
        self.assertFalse(c.queue or c.busy or c.current)
        self.assertEqual(self.post.call_count, 4)

    def test_outputs_are_local_and_sent_only_after_an_explicit_action(self):
        c = self.chat
        self.configure()
        c.send("写文档")
        self.reply("文档")
        c.messageAction(1, "save")
        key = c.outputs[0]["id"]
        self.ui.uploadTo.assert_not_called()
        c.outputAction(key, "send")
        url = self.ui.uploadTo.call_args.args[0][0]
        path = Path(url.toLocalFile())
        self.assertEqual(path.read_text(), "文档")
        path.write_text("other")
        c.outputAction(key, "send")
        self.ui.uploadTo.assert_called_once()

    def test_every_tool_requires_an_explicit_current_decision(self):
        c = self.chat
        self.configure()
        call = dict(id="turn", name="save_document", arguments=json.dumps(dict(name="清单.md", body="内容")))
        c.send("save file")
        self.reply("", [call])
        self.assertIn("未开启", c.status)
        c.enableTools(True)
        c.send("save file")
        self.reply("", [call, tool("ask_user", question="继续吗")])
        self.assertEqual(c.action["kind"], "save_document")
        path = self.ui.paths.downloads / "清单.md"
        self.assertFalse(path.exists())
        c.decide("stale", True, "")
        self.assertFalse(path.exists())
        tag = c.turn
        c.decide(tag, True, "")
        self.assertEqual(path.read_text(), "内容")
        self.assertEqual(c.action["kind"], "ask_user")
        c.decide(tag, True, "stale")
        self.assertEqual(c.action["kind"], "ask_user")
        c.decide(c.turn, False, "")
        request = json.loads(self.post.call_args.args[1].body)
        self.assertEqual(request["messages"][-1]["role"], "tool")
        self.assertIn("拒绝", request["messages"][-1]["content"])
        self.reply("done")
        self.assertFalse(c.busy)
        c.send("new")
        self.reply("", [dict(id="unknown", name="unavailable", arguments="{}")])
        self.assertFalse(c.busy)
        self.assertIn("未授权", c.status)

    def test_lookup_previews_only_names_and_rejects_changed_target(self):
        self.configure()
        c = self.chat
        self.ui.paths.downloads.mkdir()
        (self.ui.paths.downloads / "文件.txt").write_text("hidden body")
        c.enableTools(True)
        c.send("lookup")
        self.reply("", [tool("find_downloads", query="文件")])
        c.decide(c.turn, True, "")
        self.wait(lambda: c.stage == "action")
        self.assertEqual(c.action["kind"], "names")
        self.assertEqual(c.action["value"], "文件.txt")
        self.post.assert_called_once()
        c.decide(c.turn, True, "")
        self.assertNotIn(b"hidden body", self.post.call_args.args[1].body)
        self.reply("", [tool("read_webpage", url="https://example.org/test")])
        self.assertEqual(c.action["kind"], "read_webpage")
        c.decide(c.turn, True, "manual excerpt")
        self.assertIn(b"manual excerpt", self.post.call_args.args[1].body)
        c.stop()
        self.assertFalse(c.busy or c.action)

    def test_unidentified_or_expired_sessions_never_share_or_write_an_archive(self):
        c = self.chat
        for account in (self.session | {"user": {}}, self.session | {"expirationDate": 1}):
            with self.subTest(expired=account["expirationDate"] == 1):
                self.ui.account_store.save_session(account)
                c.check_account(account)
                c.activate(LOCAL)
                self.assertFalse(c.persistent)
                self.configure()
                self.assertTrue(c.send("temporary"))
                self.reply("transient")
                self.assertEqual(len(c.history), 1)
                self.assertFalse((self.ui.paths.config / "assistant").exists())
                newer = account | {"token": "different-token"}
                self.ui.account_store.save_session(newer)
                self.assertFalse(c.send("stale"))
                self.assertFalse(c.history or c.models or c.messages)
                self.assertFalse(c._keys)

    def test_refresh_archive_in_worker_and_ignore_early_cancel(self):
        c = self.chat
        self.configure()
        self.assertTrue(c.send("test"))
        self.reply("answer")
        key = c.current
        for cancelled in (True, False):
            fresh = Assistant(self.ui, None)
            self.addCleanup(fresh.shutdown)
            self.assertTrue(fresh.activate(LOCAL))
            self.assertEqual(fresh.stage, "archive")
            if cancelled:
                fresh.stop()
                QTest.qWait(75)
                self.assertFalse(fresh.models or fresh.history)
                continue
            self.wait(lambda: not fresh.busy)
            self.assertEqual(len(fresh.history), 1)
            self.assertFalse(fresh.model["hasKey"])
            fresh.open(key)
            self.assertEqual(fresh.messages[1]["text"], "answer")

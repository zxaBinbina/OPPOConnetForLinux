"""Round-trip real Qt WebSockets and synthetic desktop / mobile gateway frames."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtGui import QImage
from PySide6.QtNetwork import QHostAddress
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistant_gateway import Gateway, QWebSocket
from assistant_models import MAX_OUTPUT, ModelError
from assistant_tasks import Tasks, Task, prompt
from native_backend import NativePaths
from oppo_account import AccountSessionStore


class TaskState(unittest.TestCase):
    def test_desktop_requires_matching_execution_and_run(self):
        tasks = Tasks()
        t = tasks.selected
        t.start("one", "我的问题")
        for attrs in ({"runId": ""}, {"runId": "wrong"}, {"conversationId": "bogus"},
                      {"conversationId": "external", "displayConversationId": t.id},
                      {"runId": ["unexpected"]}):
            self.assertFalse(tasks.receive(dict(type="chunk", conversationId=t.id, runId="one",
                                                text="不应出现") | attrs))
        self.assertTrue(tasks.receive(dict(type="chunk", conversationId=t.id, runId="one", text="开始")))
        self.assertTrue(t.receive(dict(type="chunk", runId="one", text="参数", contentSegment=dict(type="tool"))))
        self.assertTrue(t.receive(dict(type="tool_chunk", runId="one", text="不应出现", toolName="test")))
        self.assertIn("test", t.state)
        self.assertEqual(t.messages[-1]["text"], "开始")
        self.assertTrue(t.receive(dict(type="done", runId="one", text="完成", usage=dict(total_tokens=21))))
        self.assertFalse(t.active)
        self.assertEqual((t.messages[-1]["text"], t.tokens), ("完成", 21))
        self.assertFalse(t.receive(dict(type="done", runId="one", text="不应覆盖")))
        t.start("two", "问题 2")
        self.assertTrue(t.receive(dict(type="error", runId="two", code="NO_LLM", message="secret")))
        self.assertIn("模型", t.state)
        self.assertFalse(t.receive(dict(type="done", runId="two", text="不应覆盖")))
        self.assertNotIn("secret", repr(t.messages))

    def test_mobile_presence_queue_deletion_and_owner(self):
        tasks = Tasks()
        desktop = tasks.selected
        event = dict(type="mobile_lane", conversationId="mobile-main", action="connected", deviceId="phone-a")
        self.assertTrue(tasks.receive(event))
        cid = "mobile-123"
        create = dict(type="sessions_sync", action="created", conversationId=cid,
                      session=dict(id=cid, title="来自手机", ownerDeviceId="phone-a"), ownerDeviceId="phone-a")
        self.assertFalse(tasks.receive(create | dict(ownerDeviceId="wrong")))
        self.assertTrue(tasks.receive(create))
        task = tasks.items[cid]
        self.assertTrue(task.online)
        self.assertEqual(task.title, "来自手机")
        for run in ["1", "2"]:
            self.assertTrue(tasks.receive(dict(type="turn_user", conversationId=cid, runId=run, text=run)))
        for run in ["2", "1"]:
            self.assertTrue(tasks.receive(dict(type="done", conversationId=cid, runId=run, text="回复" + run)))
        self.assertEqual([m["text"] for m in task.messages], ["1", "回复1", "2", "回复2"])
        self.assertFalse(tasks.receive(dict(type="chunk", conversationId=cid, runId="2", text="迟到")))
        self.assertTrue(tasks.receive(dict(type="chat_history_sync", conversationId=cid)))
        self.assertTrue(tasks.receive(event | dict(action="disconnected")))
        self.assertFalse(task.online)
        self.assertFalse(tasks.receive(dict(type="turn_user", conversationId=cid, text="迟到")))
        self.assertTrue(tasks.receive(event))
        tasks.current = cid
        self.assertTrue(tasks.receive(create | dict(action="deleted")))
        self.assertNotIn(cid, tasks.items)
        self.assertIs(tasks.selected, desktop)

    def test_size_limits_tool_markers_and_manual_answer(self):
        task = Task()
        task.start("run", "text")
        intr = dict(kind="ask_user", question="需要继续吗", candidates=["允许", "拒绝"], defaultReply="允许")
        self.assertTrue(task.receive(dict(type="interrupt", runId="run", interrupt=intr)))
        self.assertEqual(task.choices, ["允许", "拒绝"])
        self.assertTrue(task.active)
        task.stop("结束")
        self.assertFalse(task.question or task.choices)
        task.start("2", "next")
        task.receive(dict(type="chunk", runId="2", text="a" * MAX_OUTPUT))
        self.assertLessEqual(sum(len(r["text"]) for r in task.messages), MAX_OUTPUT)
        task.receive(dict(type="chunk", runId="2", text="b"))
        self.assertFalse(task.active)
        for value in ("/home/me/doc.JPG", "看下 file:///tmp/a%20b.pdf", r"c:\test.png",
                      "downloadINFO {}", "\x00", " ", "x" * 16001):
            with self.assertRaises(ModelError):
                prompt(value)
        self.assertEqual(prompt(" 普通的文字   "), "普通的文字")


class Ui(QObject):
    toast = Signal(str)


@unittest.skipIf(QWebSocket is None, "PySide6 QtWebSockets not installed")
class Wire(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["assistant-gateway", "-platform", "offscreen"])

    def setUp(self):
        from PySide6.QtWebSockets import QWebSocketServer
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ui = Ui()
        self.ui.paths = NativePaths(*(self.root / k for k in ("config", "run", "dl", "bin", "log")))
        self.ui.paths.prepare()
        self.ui.account_store = AccountSessionStore(self.ui.paths.config)
        self.ui.copy = MagicMock()
        self.server = QWebSocketServer("local", QWebSocketServer.SslMode.NonSecureMode)
        self.addCleanup(self.server.close)
        self.assertTrue(self.server.listen(QHostAddress("127.0.0.1")))
        self.port = str(self.server.serverPort())
        self.gateway = Gateway(self.ui)
        self.addCleanup(self.gateway.shutdown)
        self.incoming = []
        self.server.newConnection.connect(self.accept)
        self.peers = []

    def accept(self):
        peer = self.server.nextPendingConnection()
        self.peers.append(peer)
        peer.textMessageReceived.connect(lambda text: self.incoming.append(json.loads(text)))

    def wait(self, predicate):
        for _ in range(190):
            QTest.qWait(10)
            if predicate():
                return
        self.fail("WebSocket did not reach the expected state")

    def push(self, kind, **attrs):
        self.peers[-1].sendTextMessage(json.dumps(dict(type=kind, **attrs)))

    def open(self, writable=True):
        self.incoming.clear()
        self.assertTrue(self.gateway.open(self.port, "gateway-only", writable))
        self.wait(lambda: len(self.incoming))
        self.assertEqual(self.incoming.pop(), dict(type="auth", token="gateway-only", client="electron"))
        self.assertFalse(self.gateway._token or self.gateway.ready)
        self.push("ready", activeConversationIds=["mobile-active", "other"])
        self.wait(lambda: self.gateway.ready)
        self.assertEqual(self.gateway.activeCount, 2)

    def test_auth_isolation_and_bad_frame(self):
        g = self.gateway
        for port in ("0", "22", "99999", "https://host", "@localhost"):
            self.assertFalse(g.open(port, "test", False))
        with patch("assistant_gateway.own_listener", return_value=False):
            self.assertFalse(g.open(self.port, "test", False))
        self.assertFalse(g.open(self.port, "xyz\n", False))
        self.assertTrue(g.open(self.port, "example", False))
        self.wait(lambda: len(self.incoming))
        self.push("error", code="AUTH", message="example")
        self.wait(lambda: not g.connected)
        self.assertNotIn("example", g.notice)
        self.open(False)
        self.assertFalse(g.send(g.current, "拒绝"))
        self.peers[-1].sendBinaryMessage(b"hello")
        self.wait(lambda: not g.connected)
        self.assertFalse(g.messages)
        self.open()
        self.peers[-1].sendTextMessage("{")
        self.wait(lambda: not g.connected)
        self.assertNotIn("gateway-only", g.notice)

    def test_explicit_reply_cancel_and_late_frame(self):
        g = self.gateway
        self.open()
        cid = g.current
        self.assertFalse(g.send("other", "first"))
        self.assertFalse(g.send(cid, "/tmp/a.png"))
        self.assertTrue(g.send(cid, "first"))
        self.wait(lambda: self.incoming)
        msg = self.incoming.pop()
        self.assertEqual(msg["type"], "message")
        self.assertEqual(msg["conversationId"], cid)
        target = dict(conversationId=cid, runId=msg["runId"])
        self.push("interrupt", **target, interrupt=dict(kind="ask_user", question="是否继续", candidates=["好"]))
        self.wait(lambda: g.question)
        self.assertFalse(self.incoming)
        self.assertTrue(g.send(cid, "否"))
        self.wait(lambda: self.incoming)
        self.assertEqual(self.incoming.pop(), dict(type="reply", client="electron", text="否", **target))
        self.push("chunk", **target, text="abc")
        self.push("done", **target, text="确认完成", usage=dict(total_tokens=34),
                  artifacts=[dict(path="/etc/hosts")])
        self.wait(lambda: not g.busy)
        self.assertEqual(g.messages[-1]["text"], "确认完成")
        self.assertEqual(g.tokens, 34)
        self.assertFalse(list(self.root.rglob("*.md")))
        g.messageAction(len(g.messages) - 1, "save")
        self.assertEqual((self.ui.paths.downloads / "网关回复.md").read_text(), "确认完成")
        self.assertTrue(g.send(cid, "second"))
        self.wait(lambda: self.incoming)
        last = self.incoming.pop()
        g.create()
        g.cancel(cid)
        self.assertFalse(self.incoming)
        self.assertTrue(g.localBusy)
        g.select(cid)
        g.cancel(cid)
        self.wait(lambda: self.incoming)
        self.assertEqual(self.incoming.pop(), dict(type="cancel", conversationId=cid, client="electron"))
        self.push("done", conversationId=cid, runId=last["runId"], text="迟到")
        QTest.qWait(50)
        self.assertFalse(g.busy)
        self.assertEqual(g.messages[-1]["text"], "second")
        g.forget()
        self.assertNotEqual(g.current, cid)

    def test_phone_read_only_and_refresh(self):
        self.open()
        g = self.gateway
        cid = "mobile-main"
        self.push("mobile_lane", action="connected", conversationId=cid, deviceId="A")
        self.push("turn_user", conversationId=cid, runId="one", text="手机消息")
        self.wait(lambda: g.phoneCount)
        g.select(cid)
        self.wait(lambda: g.busy)
        self.assertTrue(g.phone)
        self.assertFalse(g.send(cid, "no"))
        g.cancel(cid)
        g.forget()
        self.assertEqual(g.current, cid)
        g.refresh()
        self.wait(lambda: self.incoming)
        self.assertEqual(self.incoming, [dict(type="query_active", client="electron")])
        self.push("active_conversations", activeConversationIds=[cid])
        self.wait(lambda: g.activeCount == 1)
        self.push("done", conversationId=cid, text="手机回复", runId="one")
        self.wait(lambda: not g.busy)
        self.assertEqual(g.messages[-1]["text"], "手机回复")
        g.close()
        self.assertFalse(g.messages or g.phoneCount or g.connected)

    def test_picture_and_account_reset(self):
        self.open()
        g = self.gateway
        raw = self.root / "示例.png"
        image = QImage(80, 48, QImage.Format.Format_RGB32)
        image.fill(0xFF002244)
        self.assertTrue(image.save(str(raw)))
        g.attach(QUrl.fromLocalFile(str(raw)))
        self.wait(lambda: g.picture)
        self.assertTrue(g.send(g.current, "分析"))
        self.wait(lambda: self.incoming)
        message = self.incoming.pop()
        self.assertTrue(message["attachments"][0].startswith("data:image/jpeg;base64,"))
        self.assertNotIn(str(self.root), repr(message))
        self.assertFalse(g.picture)
        session = dict(user=dict(ssoId="test"), token="account-token", expirationDate=time.time() + 1000)
        self.ui.account_store.save_session(session)
        g.cancel(g.current)
        self.wait(lambda: not g.connected)
        self.assertFalse(g.messages or self.incoming)
        self.assertFalse(g.open(self.port, "account-token", True))
        self.open()
        self.assertFalse(g.messages)
        self.assertNotIn("gateway-only", repr([p.read_bytes() for p in self.root.rglob("*") if p.is_file()]))

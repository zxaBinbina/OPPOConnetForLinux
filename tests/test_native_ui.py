"""Drive the actual desktop QML offscreen, using temporary settings and synthetic devices."""
from pathlib import Path
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class NativeUiTests(unittest.TestCase):
    def test_offscreen_interactions(self):
        # Initialize the WebEngine and software scene graph before Qt startup
        # in a dedicated process, independent of the controller test order.
        result = subprocess.run([sys.executable, __file__, "--qt"], cwd=ROOT,
                                capture_output=True, text=True, timeout=360)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__" and "--qt" in sys.argv:
    os.environ.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software", QT_SCALE_FACTOR="1",
                      PULSE_SERVER="unix:/dev/null", PIPEWIRE_REMOTE="oppo-invalid-test-remote")
    sys.path.insert(0, str(ROOT / "src"))
    from PySide6.QtCore import QRect, Qt, QUrl
    from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
    from PySide6.QtQuickControls2 import QQuickStyle
    from PySide6.QtTest import QSignalSpy, QTest
    from PySide6.QtWebEngineQuick import QtWebEngineQuick
    from PySide6.QtWidgets import QApplication
    from native_backend import NativePaths, file_command
    from native_controller import NativeController
    from quick_client import load_main_window

    class DesktopScenarios(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            QQuickStyle.setStyle("Basic")
            QtWebEngineQuick.initialize()
            cls.app = QApplication([])

        def setUp(self):
            folder = tempfile.TemporaryDirectory(prefix="oppo-ui-")
            self.addCleanup(folder.cleanup)
            root = Path(folder.name)
            self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(root / "xdg")))
            self.paths = NativePaths(root / "config", root / "run", root / "downloads", root / "binary", root / "log")
            self.paths.prepare()
            with patch("native_controller.detect_interfaces", return_value=[]):
                self.ctrl = NativeController(self.paths, attach=True)
            self.ctrl.timer.stop()
            self.command = self.enterContext(patch.object(self.ctrl, "command", return_value=True))
            self.engine = QQmlApplicationEngine()
            self.warnings = []
            self.engine.warnings.connect(lambda errors: self.warnings.extend(e.toString() for e in errors))
            self.win = load_main_window(self.engine, self.ctrl)
            QTest.qWait(80)

        def tearDown(self):
            self.win.close()
            self.ctrl.shutdown()
            self.engine.deleteLater()
            QTest.qWait(30)
            self.assertEqual(self.warnings, [])

        def items(self, parent):
            for child in parent.childItems():
                if child.isVisible():
                    yield child
                    yield from self.items(child)

        def item(self, name):
            for item in self.items(self.win.contentItem()):
                if item.objectName() == name:
                    return item
            self.fail(f"Missing {name} on page {self.win.property('section')}")

        def center(self, name):
            item = self.item(name)
            point = item.mapToScene(item.boundingRect().center()).toPoint()
            self.assertTrue(self.win.contentItem().boundingRect().contains(point), name)
            return point

        def click(self, name, modifiers=Qt.NoModifier, button=Qt.LeftButton, wait=65):
            QTest.mouseClick(self.win, button, modifiers, self.center(name))
            QTest.qWait(wait)

        def scroll_to(self, name):
            item = self.item(name)
            ancestor = item.parentItem()
            while ancestor:
                if ancestor.property("contentY") is not None:
                    height = ancestor.height()
                    center = item.mapToItem(ancestor, item.boundingRect().center()).y()
                    offset = ancestor.property("contentY") + center - height / 2
                    ancestor.setProperty("contentY", max(0, min(ancestor.property("contentHeight") - height, offset)))
                    QTest.qWait(65)
                    return
                ancestor = ancestor.parentItem()
            self.fail(f"No scrolling parent for {name}")

        def screenshot(self, name):
            folder = os.environ.get("OPPO_TEST_SCREENSHOTS")
            if folder:
                QTest.qWait(160)
                path = Path(folder) / (name + ".png")
                path.parent.mkdir(parents=True, exist_ok=True)
                self.assertTrue(self.win.grabWindow().save(str(path)))

        def escape(self):
            QTest.keyClick(self.win, Qt.Key_Escape)
            QTest.qWait(60)

        def wait_search(self):
            for _ in range(100):
                QTest.qWait(20)
                if not self.ctrl.search.busy:
                    return
            self.fail("Local search did not finish")

        def assert_image_rendered(self, name):
            # Qt decodes images asynchronously, including local PNGs on the
            # software backend. Keep processing events until a frame is ready.
            for _ in range(80):
                QTest.qWait(25)
                if self.item(name).property("paintedWidth") > 0:
                    return
            self.fail(f"{name} did not render within 2 seconds")

        def device(self, connected=True):
            self.ctrl.update(self.ctrl.connectionChanged, running=True, hasPaired=True,
                             connected=connected, deviceName="测试设备", fileReady=connected,
                             devices=[{"name": "测试设备", "connected": connected}])
            QTest.qWait(280)

        def test_welcome_pairing_login(self):
            self.assertEqual((self.win.width(), self.win.height()), (960, 688))
            self.click("welcomeManual", wait=200)
            self.assertTrue(self.item("usbTab").isEnabled())
            self.escape()
            # Compile WebEngine components without opening a network session.
            for source in ("AccountLoginPane.qml", "NotesPane.qml"):
                component = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "ui" / source)))
                self.assertTrue(component.isReady(), component.errorString())
            spy = QSignalSpy(self.ctrl.accountLoginRequested)
            self.click("welcomePrimary", wait=0)
            self.assertEqual(spy.count(), 1)
            self.ctrl.accountLoginFinished.emit()
            QTest.qWait(180)
            self.device(False)
            self.click("addDevice", wait=200)
            self.click("usbTab")
            self.click("usbConnect")
            self.command.assert_called_once_with("connect usb")

        def test_nearby_device_picker_is_foreground_only_and_uses_row_handle(self):
            import socket
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(self.paths.runtime / "oplus-connectd.sock"))
                listener.listen()
                listener.settimeout(0.6)
                self.device(False)
                self.click("addDevice", wait=190)
                self.click("nearbyTab")
                devices = [
                    dict(token="1"*32, name="一加测试手机", paired=True, tablet=False, lan=True),
                    dict(token="2"*32, name="会议室平板", paired=False, tablet=True, lan=True),
                    dict(token="3"*32, name="备用手机", paired=False, tablet=False, lan=False),
                ]
                with listener.accept()[0] as client:
                    client.settimeout(0.6)
                    self.assertEqual(client.recv(256), b"discovery search\n")
                    client.sendall((json.dumps(dict(nearby=1, devices=devices)) + "\n").encode())
                    QTest.qWait(140)
                self.assertFalse(self.item("nearbyConnect2").isEnabled())
                self.screenshot("nearby-picker")
                self.click("nearbyConnect1")
                self.command.assert_called_once_with("connect nearby " + "2"*32)
                self.click("qrTab")
                self.assertEqual(self.ctrl.nearby.devices, [])
                self.assertFalse(self.ctrl.nearby._poll.isActive())
                self.escape()
                with patch.object(self.ctrl, "refreshDevices"):
                    self.click("refreshDevices", wait=160)
                self.assertTrue(self.item("nearbyTab").property("active"))
                self.escape()
                self.assertFalse(self.ctrl.nearby._poll.isActive())

        def test_chat_navigation_ball_and_lazy_official_page(self):
            self.assertTrue(self.item("nav-assistant").isEnabled())
            self.click("nav-assistant")
            self.assertEqual(self.win.property("section"), "assistant")
            self.assertFalse(self.ctrl.assistantWeb.active)
            self.screenshot("assistant-welcome")
            component = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "ui" / "AssistantChat.qml")))
            self.assertTrue(component.isReady(), component.errorString())
            self.assertEqual(self.item("assistantOpenWeb").property("text"), "登录 OPPO 账号")
            with patch.object(self.ctrl, "openAccountLogin") as login:
                self.click("assistantOpenWeb")
                login.assert_called_once()
            self.click("assistantSettings", wait=190)
            self.click("assistantBallSwitch")
            self.assertTrue(self.item("assistantBallSwitch").property("checked"))
            self.escape()
            self.click("nav-devices")
            main = self.win
            self.win = next(w for w in self.app.topLevelWindows() if w.objectName() == "assistantBall" and w.isVisible())
            try:
                self.click("assistantBallButton")
            finally:
                self.win = main
            self.assertEqual(main.property("section"), "assistant")
            self.assertFalse(self.ctrl.assistantWeb.active)
            self.click("assistantSettings", wait=190)
            self.click("assistantBallSwitch")
            self.assertFalse(self.item("assistantBallSwitch").property("checked"))

        def test_assistant_gateway_connect_chat_phone_and_leave(self):
            g = self.ctrl.assistantGateway
            if not g.available:
                self.skipTest("QtWebSockets unavailable")
            from PySide6.QtNetwork import QHostAddress
            from PySide6.QtWebSockets import QWebSocketServer
            server = QWebSocketServer("local", QWebSocketServer.SslMode.NonSecureMode)
            self.addCleanup(server.close)
            self.assertTrue(server.listen(QHostAddress("127.0.0.1")))
            peers, frames = [], []

            def incoming(text):
                obj = json.loads(text)
                frames.append(obj)
                if obj["type"] == "auth":
                    peers[0].sendTextMessage(json.dumps(dict(type="ready", activeConversationIds=[])))

            def receive():
                peer = server.nextPendingConnection()
                peer.textMessageReceived.connect(incoming)
                peers.append(peer)

            server.newConnection.connect(receive)
            self.win.resize(880, 620)
            self.click("nav-assistant")
            self.click("assistantGateway")
            self.assertFalse(self.item("gatewayWrite").property("checked"))
            self.item("gatewayPort").setProperty("text", str(server.serverPort()))
            self.item("gatewayToken").setProperty("text", "local-test")
            self.click("gatewayWrite")
            self.screenshot("gateway-connect")
            self.click("gatewayConnect", wait=180)
            self.assertTrue(g.ready and g.writable)
            self.item("gatewayInput").setProperty("text", "请帮我整理本周的项目进展。")
            self.click("gatewaySend")
            self.assertEqual(frames[-1]["type"], "message")
            self.assertTrue(g.busy)
            peers[0].sendTextMessage(json.dumps(dict(type="done", conversationId=g.current,
                                                    runId=frames[-1]["runId"], text="本周我们完成了新版本的连接测试。")))
            QTest.qWait(90)
            self.assertFalse(g.busy)
            self.assertEqual(self.item("assistantMessage-1").property("text"), g.messages[-1]["text"])
            self.screenshot("gateway-task")
            for obj in (dict(type="mobile_lane", action="connected", deviceId="phone"),
                        dict(type="turn_user", text="手机上的对话", runId="phone-run"),
                        dict(type="done", text="来自其他设备的消息", runId="phone-run")):
                peers[0].sendTextMessage(json.dumps(obj | dict(conversationId="mobile-phone")))
            QTest.qWait(150)
            self.click("gatewayTask-0")
            self.assertTrue(g.phone)
            self.assertFalse({"gatewayInput", "gatewaySend", "gatewayStop"}.intersection(
                item.objectName() for item in self.items(self.win.contentItem())))
            self.screenshot("gateway-phone")
            self.click("gatewayNew")
            self.assertFalse(g.phone or g.messages)
            self.click("gatewayDisconnect", wait=170)
            self.click("gatewayLeave")
            self.assertFalse(g.connected)
            self.assertTrue(self.item("assistantGateway").isVisible())

        def test_assistant_pair_after_precheck_then_stop_and_bind(self):
            import time
            from assistant_models import Client
            from assistant_pair import encoder
            try:
                encoder()
            except OSError:
                self.skipTest("libqrencode unavailable")
            self.win.resize(880, 620)
            s = dict(token="test-qr", user=dict(ssoId="123456789"), brand="Heytap",
                     countryCode="CN", expirationDate=time.time() + 900)
            self.ctrl.account_store.save_session(s)
            self.ctrl._sync_account_state()
            self.ctrl.data["computerName"] = "测试电脑 + 窗口"
            (self.paths.config / "device-id.txt").write_text("A2150000ABCD")
            c, p = self.ctrl.assistant, self.ctrl.assistantPair
            self.enterContext(patch("assistant_controller.official_client",
                                    return_value=Client("test-ui", (("mock", "小布模型"),))))
            submit = self.enterContext(patch.object(c.transport, "submit"))

            def fake(address, token, stop, emit):
                emit("ready")
                stop.wait(6)

            listen = self.enterContext(patch("assistant_pair.listen", side_effect=fake))
            self.click("nav-assistant")
            self.click("assistantNext")
            self.click("assistantCheck")
            submit.assert_called_once()
            c.transport.completed.emit(c.turn, 0, [])
            QTest.qWait(70)
            self.assertTrue(c.allowed)
            self.click("assistantPhonePair", wait=200)
            listen.assert_not_called()
            self.screenshot("assistant-before-pair")
            self.click("pairConnect", wait=160)
            self.assertTrue(p.active and p.qr)
            self.assert_image_rendered("assistantPairCode")
            self.screenshot("assistant-pair-qr")
            self.click("pairClose", wait=180)
            self.assertFalse(p.active or p.qr)
            self.click("assistantPhonePair", wait=180)
            self.click("pairConnect", wait=180)
            p._handle(p._tag, "bound", "phone-1234")
            QTest.qWait(100)
            self.assertFalse(p.active or p.qr)
            self.assertEqual(p.paired, "…1234")
            self.screenshot("assistant-pair-bound")
            self.click("pairForget")
            self.assertFalse(p.paired)
            self.escape()

        def enter_personal_model(self):
            self.win.resize(880, 620)
            self.click("nav-assistant")
            self.click("assistantPersonal", wait=210)
            self.item("assistantBase").setProperty("text", "http://127.0.0.1:11434/v1")
            self.item("assistantModelName").setProperty("text", "本地测试")
            self.item("assistantModelId").setProperty("text", "mock")
            self.screenshot("assistant-model")
            self.click("assistantSaveModel")
            self.assertEqual(self.ctrl.assistant.model["model"], "mock")
            self.assertTrue(self.item("assistantInput").isVisible())

        def test_personal_model_attach_respond_export_history(self):
            c = self.ctrl.assistant
            submit = self.enterContext(patch.object(c.transport, "submit"))
            self.enter_personal_model()
            self.assertFalse(c.tools)
            path = self.paths.downloads / "参考材料.txt"
            path.parent.mkdir(exist_ok=True)
            path.write_text("用于测试的小段文字。")
            c.attach([QUrl.fromLocalFile(str(path))])
            for _ in range(100):
                QTest.qWait(20)
                if not c.busy:
                    break
            self.assertEqual(len(c.attachments), 1)
            self.item("assistantInput").setProperty("text", "请帮我总结文档")
            self.screenshot("assistant-ready")
            self.click("assistantPreview-0", wait=200)
            self.assertEqual(self.item("assistantPreviewText").property("text"), path.read_text())
            self.escape()
            submit.assert_not_called()
            self.click("assistantSubmit")
            submit.assert_called_once()
            self.assertEqual(c.stage, "chat")
            self.assertFalse(c.attachments)
            content = '这是一份演示文档。\n<img src="https://example.invalid/file"> 只按文字显示。'
            c.transport.chunk.emit(c.turn, content)
            QTest.qWait(100)
            self.assertEqual(self.item("assistantMessage-1").property("text"), content)
            c.transport.completed.emit(c.turn, 50, [])
            QTest.qWait(80)
            self.click("assistantExport-1")
            self.assertEqual((self.paths.downloads / "助手回复.md").read_text(), content)
            self.screenshot("assistant-answer")
            self.click("assistantOutputs", wait=200)
            self.assertFalse(self.item("assistantDeliver-0").isEnabled())
            self.escape()
            self.click("assistantNew")
            self.assertFalse(c.current)
            self.click("assistantHistory", wait=200)
            self.click("assistantPin-0")
            self.assertTrue(c.history[0]["pinned"])
            self.screenshot("assistant-history")
            self.click("assistantRename-0", wait=180)
            self.item("assistantHistoryTitle").setProperty("text", "我的文档")
            self.click("assistantApplyHistory")
            self.assertEqual(c.history[0]["title"], "我的文档")
            self.click("assistantHistoryRow-0")
            self.assertEqual(c.title, "我的文档")
            self.assertEqual(c.tokens, 50)
            self.click("assistantHistory", wait=180)
            self.click("assistantDelete-0", wait=180)
            self.click("assistantApplyHistory")
            self.assertFalse(c.history or c.current)

        def test_personal_queue_controls_and_explicit_stop(self):
            self.win.resize(880, 620)
            c = self.ctrl.assistant
            submit = self.enterContext(patch.object(c.transport, "submit"))
            self.enter_personal_model()
            for draft in ["看看第一段", "请整理成表格", "这条不发送", "输出标题"]:
                self.item("assistantInput").setProperty("text", draft)
                self.click("assistantSubmit")
            self.assertEqual(self.item("assistantQueue").property("count"), 3)
            self.click("assistantUnqueue-1")
            self.assertEqual([row["text"] for row in c.queue], ["请整理成表格", "输出标题"])
            self.screenshot("assistant-queue")
            c.transport.chunk.emit(c.turn, "模拟答复")
            c.transport.completed.emit(c.turn, 10, [])
            QTest.qWait(80)
            self.assertEqual(submit.call_count, 2)
            self.assertEqual(c.messages[2]["text"], "请整理成表格")
            self.click("assistantStop")
            self.assertFalse(c.busy or c.queue)
            self.assertEqual(self.item("assistantSubmit").property("text"), "发送")

        def test_personal_tool_confirmation_and_navigation_during_reply(self):
            c = self.ctrl.assistant
            submit = self.enterContext(patch.object(c.transport, "submit"))
            self.enter_personal_model()
            self.click("assistantTools")
            self.assertTrue(c.tools)
            self.item("assistantInput").setProperty("text", "做一个计划")
            self.click("assistantSubmit")
            self.click("nav-devices")
            c.transport.completed.emit(c.turn, 15, [
                dict(id="tool1", name="ask_user", arguments=json.dumps(dict(question="准备几天的计划？")))])
            self.assertEqual(c.stage, "action")
            self.click("nav-assistant", wait=210)
            self.assertEqual(self.item("assistantActionText").property("text"), "准备几天的计划？")
            self.assertFalse(self.item("assistantAllow").isEnabled())
            self.escape()
            self.click("assistantReview", wait=190)
            self.item("assistantActionReply").setProperty("text", "三天")
            self.screenshot("assistant-review")
            submit.assert_called_once()
            self.click("assistantAllow")
            self.assertEqual(submit.call_count, 2)
            self.assertTrue(c.busy)
            self.click("assistantStop")
            self.assertFalse(c.busy)
            self.click("assistantBack")
            self.click("assistantNext")
            self.assertFalse(c.allowed)
            self.assertFalse(self.item("assistantSubmit").isEnabled())
            with patch.object(self.ctrl, "openAccountLogin") as login:
                self.click("assistantCheck")
                login.assert_called_once()
            component = QQmlComponent(self.engine, QUrl.fromLocalFile(str(ROOT / "ui" / "AssistantBrowser.qml")))
            self.assertTrue(component.isReady(), component.errorString())
            self.assertEqual(submit.call_count, 2)

        def test_preferences_and_content_sync(self):
            self.click("settings", wait=200)
            self.assertTrue(self.item("settings-assistant").isEnabled())
            color = self.win.color()
            self.click("appearance")
            self.click("menu-2")
            self.assertNotEqual(color, self.win.color())
            self.click("settings-connect")
            initial = self.ctrl.clipboardOn
            self.assertFalse(self.ctrl.richClipboard)
            self.click("richClipboardSwitch")
            self.assertFalse(self.ctrl.imageClipboard)
            self.click("imageClipboardSwitch")
            self.click("clipboardSwitch")
            config = json.loads((self.paths.config / "config.json").read_text())
            self.assertEqual(config["castScreenSettingMap"]["linux"]["peerClipboardOn"], not initial)
            self.assertTrue(config["castScreenSettingMap"]["linux"]["richClipboard"])
            self.assertTrue(config["castScreenSettingMap"]["linux"]["imageClipboard"])
            self.assertFalse(self.item("imageClipboardSwitch").isEnabled())
            self.escape()
            self.assertEqual(self.win.property("section"), "devices")
            self.device()
            self.click("card-sync", wait=200)
            self.click("sync-new", wait=200)
            self.assertTrue(self.item("clipboardSwitch").isEnabled())
            self.assertTrue(self.ctrl.fileReminders)
            self.scroll_to("hideDuringShare")
            self.assertTrue(self.item("hideDuringShare").property("checked"))
            self.click("hideDuringShare")
            self.assertFalse(self.ctrl.hideWhileSharing)
            self.scroll_to("fileReminderSwitch")
            self.click("fileReminderSwitch")
            config = json.loads((self.paths.config / "config.json").read_text())
            self.assertFalse(self.ctrl.fileReminders)
            self.assertFalse(config["Newfilereminder"])
            self.assertFalse(config["castScreenSettingMap"]["linux"]["hideNotificationsWhileSharing"])
            self.assertEqual(config["castScreenSettingMap"]["linux"]["peerClipboardOn"], not initial)
            self.escape()
            self.click("card-sync", wait=200)
            self.click("syncSettings", wait=200)
            self.assertFalse(self.item("fileReminderSwitch").property("checked"))
            self.escape()
            self.click("card-sync", wait=200)
            self.click("sync-notifications")
            self.assertEqual(self.win.property("section"), "notifications")

        def test_handoff_replacement_aborts_pending_confirmation(self):
            import time
            self.win.resize(880, 620)
            self.enterContext(patch.object(NativePaths, "backend_available", return_value=True))
            state = dict(connected=True, device_id="021122334455", multi_device=True, selection=4, handoff_api=1,
                         devices=[dict(device_id="021122334455", device_name="演示手机")])
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            web = dict(title="https://example.org", package="org.example.mobile", kind="web", id="a"*32,
                       selection=4, until=int(time.time()) + 80)
            wifi = web | dict(title="手机网络", package="", kind="wifi", id="b"*32)
            app = web | dict(title="演示阅读", kind="app", id="c"*32)
            def publish(items):
                (self.paths.runtime / "oplus-connectd-handoff.json").write_text(json.dumps(items))
                self.ctrl.poll()
                QTest.qWait(100)
            publish([web, wifi, app])
            self.click("card-sync", wait=200)
            self.click("sync-handoff", wait=200)
            self.assertFalse(self.ctrl.handoff.items)
            self.click("enableHandoff", wait=180)
            self.assertTrue(self.ctrl.appRelay)
            self.screenshot("handoff")
            self.click("inspect-web", wait=200)
            self.assertEqual(self.item("handoffSite").property("text"), web["title"])
            self.command.reset_mock()
            publish([wifi, app])
            self.assertFalse(any(i.objectName() == "handoffConfirm" for i in self.items(self.win.contentItem())))
            self.command.assert_not_called()
            self.click("inspect-wifi", wait=200)
            self.screenshot("handoff-review")
            self.assertEqual(self.item("handoffSite").property("text"), wifi["title"])
            self.click("handoffConfirm")
            self.command.assert_called_once_with(f"handoff {wifi['id']} join")
            self.click("inspect-app", wait=180)
            self.assertEqual(self.item("castSearch").property("text"), app["package"])
            publish([])
            self.assertFalse(any(i.objectName() == "castSearch" for i in self.items(self.win.contentItem())))
            self.command.assert_called_once_with(f"handoff {wifi['id']} join")

        def test_new_file_quick_update_and_verified_download_follow_the_active_event(self):
            import time
            self.win.resize(880, 620)
            self.enterContext(patch.object(NativePaths, "backend_available", return_value=True))
            state = dict(connected=True, device_id="021122334455", selection=3, multi_device=True, transport="lan",
                         management_ready=True, file_ready=False, verified_download_api=2,
                         devices=[{"device_id": "021122334455", "device_name": "演示手机"}])
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            ready = dict(id="a"*32, name="IMG_2026.jpg", path="/storage/emulated/0/DCIM/IMG_2026.jpg",
                         size=123456, time=int(time.time()), selection=3, pending=False)
            pending = ready | dict(id="b"*32, path="", name="IMG_2027.jpg", pending=True)
            def publish(rows):
                (self.paths.runtime / "oplus-connectd-new-files.json").write_text(json.dumps(rows))
                self.ctrl.poll()
                QTest.qWait(100)
            publish([pending, ready])
            download = self.enterContext(patch.object(self.ctrl.transfer_queue, "add", return_value=True))
            self.click("card-sync", wait=200)
            self.click("sync-new", wait=200)
            self.screenshot("new-files")
            self.assertFalse(any(i.objectName() == "newFileDownload-0" for i in self.items(self.win.contentItem())))
            self.assertEqual(self.item("newFileDownload-1").property("text"), "验证并下载")
            self.click("newFilePreview-1", wait=170)
            self.assertEqual(self.item("verifyAndRetry").property("text"), "允许并预览")
            publish([pending,ready | dict(path="/storage/emulated/0/other/IMG_2026.jpg")])
            self.assertFalse(any(i.objectName() == "verifyAndRetry" for i in self.items(self.win.contentItem())))
            publish([pending,ready])
            self.click("newFileDownload-1", wait=200)
            self.assertEqual(self.item("verifiedName").property("text"), ready["name"])
            download.assert_not_called()
            publish([])
            self.assertFalse(any(i.objectName() == "verifyAndRetry" for i in self.items(self.win.contentItem())))
            download.assert_not_called()
            publish([ready])
            self.click("newFileDownload-0", wait=200)
            self.click("verifyAndRetry")
            download.assert_called_once_with("下载", [ready["path"]], device=state["device_id"], verify_adb=True)
            self.click("newFileClear")
            self.command.assert_called_with("clear_new_files 3")
            self.assertFalse(self.ctrl.incomingFiles.items)
            publish([ready])
            self.click("newFileLocate-0")
            self.assertEqual(self.win.property("section"), "files")
            self.assertEqual(self.ctrl.remotePath, "/storage/emulated/0/DCIM")

        def test_notification_reply_draft_closes_before_native_desktop_capture(self):
            import fcntl
            from phone_notifications import rows
            self.device()
            c = self.ctrl
            self.win.setProperty("section", "notifications")
            entry = dict(kind="common", app="测试应用", title="手机通知", body="讨论会",
                         token="d"*32,selection=2,reply=True)
            state = dict(connected=True, notification_api=2, selection=2)
            notices = rows([entry],state,True,False)
            c.update(c.notificationsChanged,notifications=notices)
            QTest.qWait(180)
            self.command.reset_mock()
            self.click("noticeReply-0", wait=180)
            field = self.item("noticeReplyInput")
            field.setProperty("text", "本地草稿")
            with (self.paths.runtime / "phone-notices.lock").open("r+") as visible:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(visible, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with (self.paths.runtime / "screen-sharing.lock").open("w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_SH)
                    QTest.qWait(470)
                    self.assertTrue(c.noticesPaused)
                    self.assertFalse(c.notifications)
                    self.assertFalse(any(i.objectName() == "noticeConfirm" for i in self.items(self.win.contentItem())))
                    self.assertEqual(field.property("text"), "")
                    fcntl.flock(visible, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.screenshot("notices-during-share")
            self.assertFalse(c._notice_privacy.filter(notices))
            self.assertFalse(c.noticesPaused)
            self.command.assert_not_called()

        def test_notification_templates_expiry_reply_and_masking(self):
            self.win.resize(880, 620)
            self.enterContext(patch.object(NativePaths, "backend_available", return_value=True))
            state = dict(connected=True, selection=2, device_id="021122334455", notification_api=2,
                         multi_device=True, devices=[{"device_id": "021122334455"}])
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            ring = dict(token="a"*32, selection=2, kind="call", app="手机来电", title="来电示例",
                        body="请在手机上接听来电", templates=["我在开会，稍后联系。", "有事请留言。"], decline=True)
            code = dict(token="b"*32, selection=2, kind="code", app="手机验证码", copy=True)
            notice = dict(token="c"*32, selection=2, kind="common", app="测试应用", title="演示消息",
                          body="会议地点变更", open=True, reply=True, actions=[dict(id="4", label="标为已读")])
            def publish(rows):
                (self.paths.runtime / "oplus-connectd-notifs.json").write_text(json.dumps(rows))
                self.ctrl.poll()
                QTest.qWait(100)
            publish([ring, code, notice])
            self.win.setProperty("section", "notifications")
            QTest.qWait(150)
            self.screenshot("notifications")
            self.command.reset_mock()
            self.click("noticeSms-0", wait=180)
            self.assertFalse(self.item("noticeConfirm").isEnabled())
            self.click("noticeTemplate-1")
            self.assertTrue(self.item("noticeConfirm").isEnabled())
            self.screenshot("notifications-sms")
            self.command.assert_not_called()
            status = self.paths.runtime / "oplus-connectd-state.json"
            status.write_text(json.dumps(state | dict(phone_switches={"notifications": False})))
            publish([ring, code, notice])
            self.assertFalse(self.ctrl.notifications)
            self.assertFalse(any(i.objectName() == "noticeConfirm" for i in self.items(self.win.contentItem())))
            self.command.assert_not_called()
            status.write_text(json.dumps(state))
            publish([ring, code, notice])
            self.click("noticeSms-0", wait=180)
            publish([code, notice])
            self.assertFalse(any(i.objectName() == "noticeConfirm" for i in self.items(self.win.contentItem())))
            self.command.assert_not_called()
            publish([ring, code, notice])
            self.click("noticeSms-0", wait=200)
            self.click("noticeTemplate-0")
            self.click("noticeConfirm")
            self.command.assert_called_once()
            sent = json.loads(self.command.call_args.args[0].removeprefix("notice "))
            self.assertEqual(sent, dict(token=ring["token"], selection=2, op="sms", value="0"))
            publish([code, notice])
            self.click("noticeCopy-0")
            self.assertEqual(self.command.call_count, 2)
            self.assertIn('"copy"', self.command.call_args.args[0])
            self.click("noticeReply-1", wait=180)
            self.item("noticeReplyInput").setProperty("text", "收到，谢谢。")
            self.click("noticeConfirm")
            self.assertIn("收到，谢谢。", self.command.call_args.args[0])
            self.ctrl.setPreferences(True, True, True)
            publish([ring, code, notice])
            self.screenshot("notifications-hidden")
            self.assertTrue(all(not entry["title"] and not entry["body"] for entry in self.ctrl.notifications))
            self.assertFalse(any(i.objectName().startswith(("noticeSms-", "noticeReply-", "noticeCopy-"))
                                 for i in self.items(self.win.contentItem())))

        def test_desktop_login_sound_and_copy_only_drop_while_hidden(self):
            from PySide6.QtCore import QMimeData, QPointF
            from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
            from desktop_integration import autostart_path
            with patch.object(self.ctrl, "playConnectionSound") as sound:
                self.ctrl.connectionAdded.emit()
                sound.assert_not_called()
                self.click("settings", wait=200)
                self.click("autostartSwitch")
                self.assertTrue(self.ctrl.autostart)
                self.assertTrue(autostart_path().is_file())
                self.click("autostartSwitch")
                self.assertFalse(autostart_path().exists())
                self.click("connectionSoundSwitch")
                self.ctrl.connectionAdded.emit()
                sound.assert_called_once()
            self.click("settings-connect")
            self.scroll_to("dropWindowSwitch")
            self.screenshot("drop-settings")
            self.click("dropWindowSwitch")
            self.assertTrue(self.item("dropWindowSwitch").property("checked"))
            self.escape()
            self.win.hide()
            self.device()
            main = self.win
            self.win = next(win for win in self.app.topLevelWindows() if win.objectName() == "dropWindow" and win.isVisible())
            try:
                self.screenshot("drop-window")
                path = self.paths.runtime / "测试 文件.txt"
                path.write_text("copy only")
                data = QMimeData()
                data.setUrls([QUrl.fromLocalFile(str(path))])
                def drag_event(kind, actions):
                    event = kind(QPointF(90, 35), actions, data, Qt.LeftButton, Qt.NoModifier)
                    self.app.sendEvent(self.item("floatingTarget"), event)
                    return event
                self.assertFalse(drag_event(QDragEnterEvent, Qt.MoveAction).isAccepted())
                actions = Qt.CopyAction | Qt.MoveAction
                self.assertTrue(drag_event(QDragEnterEvent, actions).isAccepted())
                drag_event(QDragMoveEvent, actions)
                dropped = drag_event(QDropEvent, actions)
                self.assertTrue(dropped.isAccepted())
                self.assertEqual(dropped.dropAction(), Qt.CopyAction)
                self.command.assert_called_once_with(file_command("put", [str(path)]))
                self.click("closeDropWindow")
                self.assertFalse(self.win.isVisible())
            finally:
                self.win = main
            self.assertFalse(main.isVisible())

        def test_autostart_without_tray_always_has_visible_window(self):
            for tray in (False, True):
                engine = QQmlApplicationEngine()
                window = load_main_window(engine, self.ctrl, keep_in_tray=tray, autostart=True)
                self.assertEqual(window.isVisible(), not tray)
                self.ctrl.showWindow.emit()
                self.assertTrue(window.isVisible())
                engine.deleteLater()
                QTest.qWait(40)

        def test_updates_and_preview_feedback_on_small_window(self):
            self.win.resize(880, 620)
            self.click("settings", wait=220)
            self.scroll_to("checkUpdates")
            with patch("client_support.check_updates", side_effect=OSError):
                self.click("checkUpdates")
                self.assertIn("无法获取", self.ctrl.support.status)
            with patch("client_support.check_updates", return_value=("有新提交", "https://github.com/", "查看提交")):
                self.click("checkUpdates")
                self.assertEqual(self.ctrl.support.status, "有新提交")
            self.scroll_to("localCounts")
            self.click("localCounts")
            self.assertTrue(self.ctrl.support.countLocally)
            self.screenshot("support-settings")
            self.click("settings-help")
            self.click("feedback", wait=200)
            self.assertFalse(self.item("feedbackOpen").isEnabled())
            self.item("feedbackTitle").setProperty("text", "测试问题")
            self.item("feedbackBody").setProperty("text", "说明演示内容")
            self.assertFalse(self.item("attachCounts").property("checked"))
            self.click("attachCounts")
            self.screenshot("feedback")
            with patch("client_support.QDesktopServices.openUrl", return_value=True) as browser:
                self.click("feedbackOpen")
                self.assertIn("issues/new?", browser.call_args.args[0].toString())

        def test_remote_privacy_settings_off_and_inactive_during_session(self):
            self.win.resize(880, 620)
            self.click("settings", wait=200)
            self.click("settings-remote")
            self.screenshot("settings")
            self.assertFalse(self.item("remoteClipboardSwitch").property("checked"))
            self.assertFalse(self.item("remoteUnlockPromptSwitch").property("checked"))
            self.assertFalse(self.item("remotePrivacyScreenSwitch").property("checked"))
            with patch.object(self.ctrl._remote_bridge, "configure") as configure:
                self.click("remoteClipboardSwitch")
                configure.assert_called_once_with(clipboard=True)
                self.click("remoteUnlockPromptSwitch")
                configure.assert_called_with(unlock_prompt=True)
                self.click("remotePrivacyScreenSwitch")
                configure.assert_called_with(privacy_screen=True)
            self.ctrl.update(self.ctrl.remoteChanged, remoteActive=True)
            QTest.qWait(30)
            for name in ("remoteClipboardSwitch", "remoteUnlockPromptSwitch", "remotePrivacyScreenSwitch",
                         "chooseRemoteShare"):
                self.assertFalse(self.item(name).isEnabled())

        def test_remote_file_session_progress_cancel_and_reconnect(self):
            self.win.resize(880, 620)
            self.ctrl.update(self.ctrl.connectionChanged, computerName="测试电脑")
            self.click("nav-remote", wait=200)
            bridge = self.ctrl._remote_bridge
            bridge.state.update(status="active", ready=True, active=True, peer_name="模拟手机",
                                session="one", files_ready=True, file_only=True, message="", device_code="",
                                incoming={"state": "receiving", "busy": True, "size": 8192,
                                          "bytes": 2048, "token": "current"},
                                transfer={"state": "sending", "busy": True, "size": 4096, "bytes": 1024, "task": 42})
            self.ctrl._sync_remote_state()
            QTest.qWait(100)
            self.assertEqual(self.item("remoteSend").property("text"), "取消发送")
            self.assertIn("发送中", self.ctrl.remoteTransfer)
            self.screenshot("remote-files")
            local = self.paths.runtime / "模拟文件.txt"
            local.write_text("test")
            url = QUrl.fromLocalFile(str(local))
            with patch.object(bridge, "send", return_value=True) as send:
                self.click("remoteSend")
                send.assert_called_once_with("cancel_send", session="one", task=42)
                self.assertIn("接收中", self.ctrl.remoteIncoming)
                self.click("remoteReceive")
                send.assert_called_with("cancel_receive", session="one", token="current")
                bridge.state["transfer"] = {}
                bridge.state["incoming"] = {"state": "done"}
                self.ctrl._sync_remote_state()
                self.assertEqual(self.item("remoteReceive").property("text"), "打开接收目录")
                self.ctrl.prepareRemoteSend()
                bridge.state["session"] = "two"
                self.ctrl.sendRemoteFiles([url])
                self.assertEqual(send.call_count, 2)
                self.ctrl.prepareRemoteSend()
                self.ctrl.sendRemoteFiles([url])
                send.assert_called_with("send_files", files=[str(local)], session="two")

        def test_remote_paste_image_and_local_files_are_reviewed_and_session_bound(self):
            from PySide6.QtCore import QMimeData
            from PySide6.QtGui import QImage
            from remote_sdk_files import file_identity
            self.win.resize(880, 620)
            self.click("nav-remote", wait=180)
            clipboard = self.app.clipboard()
            self.addCleanup(clipboard.clear)
            bridge, paste = self.ctrl._remote_bridge, self.ctrl.remotePaste
            image = QImage(300, 148, QImage.Format_RGB32)
            image.fill(Qt.blue)
            clipboard.setImage(image)
            bridge.values.update(enabled=True, clipboard=True)
            bridge.state.update(status="active", active=True, ready=True, session="one", peer_name="测试手机",
                                files_ready=True, clipboard_interval="a", transfer={}, incoming={})
            self.ctrl._sync_remote_state()
            QTest.qWait(140)
            self.click("remotePaste")
            self.assertFalse(paste.reviewing)
            with patch.object(bridge, "send", return_value=True) as send:
                clipboard.setImage(image)
                QTest.keyClick(self.win, Qt.Key_V, Qt.ControlModifier)
                QTest.qWait(200)
                self.assertTrue(paste.reviewing)
                send.assert_not_called()
                self.screenshot("remote-paste")
                self.click("confirmRemotePaste")
                self.assertEqual(send.call_args.args, ("send_clipboard",))
                packet = send.call_args.kwargs
                source = Path(packet["files"][0])
                self.assertEqual(source.stat().st_mode & 0o777, 0o600)
                self.assertEqual(QImage(str(source)).size(), image.size())
                self.assertEqual(packet["identities"], [file_identity(source.stat())])
                self.assertEqual(packet["interval"], "a")
                bridge.state["transfer"] = dict(busy=True, task=42)
                self.ctrl._sync_remote_state()
                self.assertTrue(source.exists())
                bridge.state["transfer"] = dict(state="done", busy=False, task=42)
                self.ctrl._sync_remote_state()
                self.assertFalse(source.exists())
                self.paths.downloads.mkdir(exist_ok=True)
                saved = self.paths.downloads / "接收.png"
                self.assertTrue(image.save(str(saved)))
                url = QUrl.fromLocalFile(str(saved))
                mime = QMimeData()
                mime.setUrls([url])
                clipboard.setMimeData(mime)
                self.click("remotePaste", wait=220)
                self.assertTrue(paste.reviewing)
                saved.write_text("modified")
                self.click("confirmRemotePaste")
                self.assertEqual(send.call_count, 1)
                self.assertTrue(image.save(str(saved)))
                self.click("remotePaste", wait=180)
                self.click("confirmRemotePaste")
                self.assertEqual(send.call_args.kwargs["files"], [str(saved)])
                clipboard.setImage(image)
                self.click("remotePaste", wait=180)
                bridge.state["clipboard_interval"] = ""
                self.ctrl._sync_remote_state()
                self.assertFalse(paste.reviewing)
                self.assertFalse(paste.active)
                paste.send()
                self.assertEqual(send.call_count, 2)
                bridge.state.update(clipboard_interval="b", incoming=dict(state="done", count=1, token="received"))
                self.ctrl._sync_remote_state()
                clipboard.setText("previous")
                QTest.qWait(100)
                self.click("remoteCopyFiles")
                send.assert_called_with("copy_received", session="one", interval="b", token="received")
                reply = dict(session="one", interval="b", token="received",
                             files=[dict(path=str(saved), identity=file_identity(saved.stat()))])
                bridge.receivedFiles.emit(reply | dict(interval="old"))
                self.assertEqual(clipboard.text(), "previous")
                bridge.receivedFiles.emit(reply)
                self.assertEqual(clipboard.mimeData().urls(), [url])
                self.click("remoteCopyImage")
                bridge.receivedFiles.emit(reply)
                self.assertEqual(clipboard.image().size(), image.size())

        def test_device_shortcuts_navigation_and_disconnect(self):
            self.win.resize(880, 620)
            self.device()
            for route in ("files", "mirror", "extend", "sync"):
                self.center("card-" + route)
            self.click("nav-group", wait=280)
            self.assertFalse(self.item("nav-files").isEnabled())
            self.click("collapse", wait=280)
            self.assertTrue(self.win.property("collapsed"))
            self.click("nav-mirror")
            self.assertEqual(self.win.property("section"), "mirror")
            self.click("screenSettings", wait=200)
            self.escape()
            self.click("nav-extend")
            self.assertFalse(self.item("mode-0").isEnabled())
            self.click("mode-1")
            self.click("beginScreen")
            self.command.assert_called_once_with("expand start 1")
            self.click("nav-remote")
            self.click("remoteHistory", wait=200)
            self.escape()
            self.click("nav-notes")
            self.assertEqual(self.item("welcomePrimary").property("text"), "登录账号")
            self.click("nav-devices")
            self.click("disconnect", wait=200)
            self.escape()
            self.command.assert_called_once_with("expand start 1")
            self.click("disconnect", wait=200)
            self.click("confirmAction")
            self.command.assert_called_with("disconnect")
            self.click("card-mirror")
            self.device(False)
            self.assertEqual(self.win.property("section"), "devices")
            self.assertFalse(self.win.grabWindow().isNull())

        def test_desktop_share_layout_session_audio_and_stop(self):
            self.win.resize(880, 620)
            self.device()
            self.ctrl._active_device, self.ctrl._selection = "abc001020304", 5
            self.ctrl.data.update(multiDevice=True, transport="lan")
            state = dict(connected=True, device_id=self.ctrl._active_device.upper(), selection=5,
                         multi_device=True, expand_api=2, transport="lan")
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            share = self.ctrl.share
            self.assertEqual(share.sync(state, {}), (False, 0))
            self.click("card-extend")
            self.click("mode-1")
            self.screenshot("share-extend")
            start, end = self.center("shareMobile"), self.center("sharePc")
            end.setX(end.x() - 65)
            QTest.mousePress(self.win, Qt.LeftButton, Qt.NoModifier, start)
            for n in range(1, 8):
                QTest.mouseMove(self.win, start + (end - start) * (n / 7), 20)
            QTest.mouseRelease(self.win, Qt.LeftButton, Qt.NoModifier, end)
            QTest.qWait(75)
            self.assertEqual(share.settings(1)["side"], "left")
            self.click("screenSettings", wait=180)
            self.click("shareRotation-1")
            self.click("shareSide-2")
            self.click("shareFps-2")
            self.click("shareSize-2")
            self.click("sharePrimary")
            self.click("shareAudio")
            self.click("shareControl")
            self.screenshot("share-options")
            self.click("shareSave", wait=150)
            self.assertTrue(share.settings(1)["portrait"])
            self.assertLess(self.center("shareMobile").y(), self.center("sharePc").y())
            self.screenshot("share-top")
            self.click("mode-2")
            self.assertFalse(share.settings(2)["audio"])
            self.screenshot("share-mirror")
            self.click("mode-1")
            self.click("beginScreen")
            self.assertTrue(share.pending)
            command = self.command.call_args.args[0]
            self.assertTrue(command.startswith("expand start {"))
            params = json.loads(command.split(" ", 2)[2])
            self.assertEqual((params["side"], params["fps"], params["limit"]), ("top", 30, 1920))
            self.assertTrue(params["primary"] and params["control"] and params["audio"])
            self.assertFalse(self.item("mode-2").isEnabled())
            status = dict(phase="streaming", layout="kde", width=1080, height=1920, audio="on")
            active, mode = share.sync(state, dict(expand_active=True, expand=params | dict(status=status)))
            self.ctrl.update(self.ctrl.screenChanged, expandActive=active, expandMode=mode)
            QTest.qWait(90)
            self.assertIn("1080 × 1920", self.item("screenDescription").property("text"))
            self.click("screenSettings", wait=180)
            self.assertFalse(self.item("shareRotation-1").isEnabled())
            self.click("shareAudio")
            self.command.assert_called_with("expand audio " + params["instance"] + " off")
            self.escape()
            self.click("beginScreen")
            self.command.assert_called_with("expand stop " + params["instance"])
            self.assertEqual(share.sync(state, {}), (False, 0))
            self.assertFalse(share.settings(1)["audio"])

        def test_cast_drag_review_rechecks_cover_and_requires_separate_consent(self):
            import time
            c = self.ctrl
            c._active_device, c._selection = "112233445566", 88
            screen = dict(windows=[dict(cid=0, selection=88, game=False, instance="e"*16, app="")])
            state = dict(device_id=c._active_device, connected=True, selection=88, transport="lan",
                         file_ready=False, management_ready=True, cast_export_api=1,
                         verified_download_api=2, multi_device=True)
            (self.paths.runtime / "oplus-connectd-screen.json").write_text(json.dumps(screen))
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            c.update(c.connectionChanged, connected=True, multiDevice=True, managementReady=True,
                     verifiedDownloadReady=True, transport="lan", deviceName="测试手机")
            cover = self.paths.runtime / "privacy-0.flag"
            cover.write_text("0")
            item = dict(token="2"*32, instance="e"*16, selection=88, device=c._active_device,
                        expires=int(time.time()*1000)+26000, approved=False,
                        files=[dict(name="示例.pdf",uri="/storage/emulated/0/Download/示例.pdf", size=2048)])
            snapshot = self.paths.runtime / "oplus-connectd-cast-export.json"
            snapshot.write_text(json.dumps(item))
            self.win.hide()
            c.castExport.sync(state,screen)
            QTest.qWait(200)
            self.assertTrue(self.win.isVisible())
            self.assertIn("仅限本次", self.item("phoneDropVerification").property("text"))
            self.screenshot("cast-export")
            cover.write_text("1")
            self.click("verifyPhoneDrop")
            self.command.assert_not_called()
            self.assertFalse(c.castExport.pending)
            cover.write_text("0")
            snapshot.write_text(json.dumps(item | dict(token="7"*32)))
            c.castExport.sync(state,screen)
            QTest.qWait(200)
            self.click("verifyPhoneDrop")
            self.command.assert_called_once_with("window " + "e"*16 + " export_review " + "7"*32 + " accept 0")
            self.assertFalse(c.transfer_queue.jobs)

        def test_key_mouse_desktop_drag_sends_only_on_review_and_explicit_release(self):
            import socket
            from PySide6.QtCore import QMimeData, QPointF, QPoint
            from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
            self.win.resize(880,620)
            self.device()
            state = dict(device_id="AA", connected=True, transport="lan", selection=5, multi_device=True,
                         file_ready=False, management_ready=True, verified_download_api=2, upload_api=1,
                         key_mouse_api=1,kms_drop_api=1)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            with patch.object(NativePaths, "backend_available", return_value=True):
                self.ctrl.poll()
            self.click("card-extend")
            self.click("mode-0")
            self.click("beginScreen")
            options = json.loads(self.command.call_args.args[0].split(" ",1)[-1])
            path = self.paths.runtime / "图片和文档.txt"
            path.write_text("contents")
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(path))])
            def stage():
                for kind in (QDragEnterEvent,QDragMoveEvent,QDropEvent):
                    event = kind(QPointF(70,30),Qt.CopyAction|Qt.MoveAction,mime,Qt.LeftButton,Qt.NoModifier)
                    self.app.sendEvent(self.item("kmsDrop"),event)
                    if kind is QDropEvent:
                        self.assertTrue(event.isAccepted() and event.dropAction() == Qt.CopyAction)
                QTest.qWait(90)
                self.assertEqual(self.ctrl.keyMouse.outbound.phase, "review")
            with socket.socket(socket.AF_UNIX) as phone:
                phone.settimeout(.6)
                phone.connect(str(self.paths.runtime / ("kms-" + options["instance"] + ".sock")))
                def signal(event,**attrs):
                    phone.sendall((json.dumps(dict(event=event,**attrs))+"\n").encode())
                    QTest.qWait(80)
                signal("ready",width=1080,height=2400)
                self.command.reset_mock()
                stage()
                self.screenshot("keyboard-in")
                self.click("cancelKmsApp")
                self.command.assert_not_called()
                stage()
                self.click("kmsApp")
                self.command.assert_called_once()
                verb,req = self.command.call_args.args[0].split(" ",1)
                req = json.loads(req)
                self.assertEqual((verb,req["instance"],req["selection"]),("kms_drop",options["instance"],5))
                self.assertEqual(req["files"][0]["ino"],path.stat().st_ino)
                self.assertNotIn("x",req)
                signal("drag_ready",id=req["id"])
                self.screenshot("keyboard-steer")
                pt = self.center("kmsPlace")
                QTest.mousePress(self.win, Qt.LeftButton, Qt.NoModifier, pt)
                QTest.qWait(30)
                enter = json.loads(phone.recv(1024))
                self.assertEqual((enter["action"],enter["id"],enter["side"]),("drag_enter",req["id"],0))
                signal("drag_entered",id=req["id"])
                target = pt + QPoint(44,-30)
                QTest.mouseMove(self.win,target)
                QTest.qWait(130)
                QTest.mouseRelease(self.win,Qt.LeftButton,Qt.NoModifier,target)
                QTest.qWait(40)
                actions = [json.loads(l) for l in phone.recv(4096).splitlines()]
                self.assertEqual([a["action"] for a in actions],["motion","drag_release"])
                self.assertTrue(actions[0]["x"]>540 and actions[0]["y"]<0)
                signal("drag_released",id=req["id"])
                self.assertFalse(self.ctrl.keyMouse.outbound.phase)
                self.assertFalse(self.ctrl.keyMouse.focused)
                self.assertEqual(self.ctrl.transfer_queue.jobs[0]["state"],"waiting")
                self.assertFalse(self.ctrl.transfers[0]["retry"])
                job = self.ctrl.transfer_queue.jobs[0]
                report = dict(id=job["id"], device="AA", state="done", bytes=8, total=8)
                (self.paths.runtime / ("transfer-" + job["id"] + ".json")).write_text(json.dumps(report))
                self.ctrl.transfer_queue.tick()
                for method in ("escape", "rotate"):
                    stage()
                    self.click("kmsApp")
                    ident = self.ctrl.transfer_queue.jobs[0]["id"]
                    signal("drag_ready", id=ident)
                    if method == "escape":
                        QTest.keyClick(self.win, Qt.Key_F12)
                        QTest.qWait(70)
                    else:
                        signal("ready",width=2400,height=1080)
                    self.assertEqual(json.loads(phone.recv(4096)),dict(action="drag_cancel",id=ident))
                    self.assertFalse(self.ctrl.keyMouse.outbound.phase)
                    self.command.assert_called_with("peer aa cancel_transfer " + ident)
                    report.update(id=ident,state="cancelled")
                    (self.paths.runtime / ("transfer-" + ident + ".json")).write_text(json.dumps(report))
                    self.ctrl.transfer_queue.tick()
                mime.setUrls([QUrl.fromLocalFile(str(path.parent))])
                stage()
                self.assertFalse(self.item("kmsApp").isEnabled())
                self.click("cancelKmsApp")
                mime.setUrls([QUrl.fromLocalFile(str(path))])
                stage()
                self.click("kmsInbox")
                self.assertEqual(self.ctrl.transfer_queue.jobs[0]["action"],"导入")
                self.assertEqual(json.loads(self.command.call_args.args[0].split(" ",1)[1])["op"],"push")

        def test_key_mouse_pad_uses_the_selected_phone_and_releases_focus(self):
            import socket
            self.win.resize(880, 620)
            self.device()
            self.ctrl._active_device = "aa"
            self.ctrl._selection = 5
            state = dict(connected=True, device_id="AA", selection=5, multi_device=True, key_mouse_api=1,
                         file_ready=True, transfer_api=1, transport="lan", peer="192.0.2.1")
            self.ctrl._ready_peers.add("aa")
            self.ctrl._tracked = True
            self.ctrl.data.update(fileReady=True, managementReady=True, multiDevice=True)
            check = self.enterContext(patch.object(self.ctrl, "write_file_request", return_value=True))
            def confirm_details():
                request = check.call_args.args[0]
                self.assertEqual(request["api"], "file.info.search")
                row = dict(filePath=files[0]["uri"], fileSize=201, fileType="txt", fileName="样本",
                           fileFormat="txt", folderItem=0, lastModifyDate="2027/01/01 18:30:00")
                message = dict(request, result=dict(result=[row]))
                self.ctrl.buffer.extend((json.dumps(message)+"\n").encode())
                with patch.object(self.ctrl, "oshare") as wire:
                    wire.readAll.return_value = b""
                    self.ctrl.read_oshare()
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            link = self.ctrl.keyMouse
            link.sync(state)
            self.click("card-extend")
            self.click("mode-0")
            self.click("screenSettings", wait=150)
            self.click("keyMouseSide-1")
            self.item("keyMouseSpeed").setProperty("value", 125)
            self.screenshot("keyboard-options")
            self.click("keyMouseSave")
            self.assertEqual((link.side, link.edge, link.speed), (1, False, 125))
            self.click("beginScreen")
            verb, options = self.command.call_args.args[0].split(" ", 1)
            self.assertEqual(verb, "kms")
            options = json.loads(options)
            self.assertEqual((options["side"], options["selection"]), (1, 5))
            self.assertFalse(self.item("mode-1").isEnabled())
            with socket.socket(socket.AF_UNIX) as phone:
                phone.settimeout(1)
                phone.connect(str(self.paths.runtime / ("kms-" + options["instance"] + ".sock")))
                phone.sendall(b'{"event":"connecting"}\n{"event":"waiting"}\n')
                QTest.qWait(60)
                self.assertFalse(link.ready)
                phone.sendall(b'{"event":"ready","width":1000,"height":2100}\n')
                QTest.qWait(80)
                self.assertTrue(link.ready)
                self.screenshot("keyboard-sharing")
                self.click("keyMouseInput")
                self.assertTrue(link.inWindow)
                QTest.keyClick(self.win, Qt.Key_A)
                QTest.keyClick(self.win, Qt.Key_F12)
                QTest.qWait(100)
                self.assertFalse(link.focused)
                sent = [json.loads(line) for line in phone.recv(4096).splitlines()]
                self.assertEqual(sent[0], dict(action="enter", side=1, fraction=.5))
                self.assertEqual([x["down"] for x in sent if x.get("vk") == 65], [True, False])
                self.assertEqual(sent[-1]["action"], "leave")
                self.click("keyMouseInput")
                phone.sendall(b'{"event":"returned","fraction":0.8}\n')
                QTest.qWait(80)
                self.assertFalse(link.focused)
                phone.recv(4096)
                files = [dict(uri="/storage/emulated/0/Download/样本.txt", name="样本.txt", size=201)]
                offer = dict(event="drop_offer", task="P45", files=files)
                phone.sendall((json.dumps(offer) + "\n").encode())
                QTest.qWait(200)
                self.screenshot("phone-drop")
                self.assertFalse(self.ctrl.transfer_queue.jobs)
                self.click("acceptPhoneDrop")
                self.assertEqual(json.loads(phone.recv(4096)), dict(action="drop", task="P45", decision="accept"))
                self.assertFalse(self.ctrl.transfer_queue.jobs)
                phone.sendall(b'{"event":"drop_accepted","task":"P45"}\n')
                QTest.qWait(100)
                self.assertFalse(self.ctrl.transfer_queue.jobs)
                confirm_details()
                job, = self.ctrl.transfer_queue.jobs
                self.assertEqual((job["path"], job["device"], job["state"]), (files[0]["uri"], "aa", "waiting"))
                report = dict(id=job["id"], device="AA", state="done", bytes=201, total=201, saved="样本.txt")
                (self.paths.runtime / ("transfer-" + job["id"] + ".json")).write_text(json.dumps(report))
                self.ctrl.transfer_queue.tick()
                self.assertEqual(json.loads(phone.recv(4096)), dict(action="drop", task="P45", decision="saved"))
                QTest.qWait(160)
                state.update(file_ready=False, management_ready=True, verified_download_api=2)
                (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
                with patch.object(NativePaths, "backend_available", return_value=True), patch.object(self.ctrl, "refreshRemoteStatus"):
                    self.ctrl.poll()
                self.assertFalse(self.ctrl._tracked)
                self.assertTrue(self.ctrl.verifiedDownloadReady)
                phone.sendall((json.dumps(dict(offer, task="P46")) + "\n").encode())
                QTest.qWait(180)
                self.assertIn("无线调试", self.item("phoneDropVerification").property("text"))
                self.assertFalse(any(i.objectName() == "acceptPhoneDrop" for i in self.items(self.win.contentItem())))
                self.screenshot("phone-drop-verified")
                self.click("verifyPhoneDrop")
                self.assertEqual(json.loads(phone.recv(4096)), dict(action="drop", task="P46", decision="accept"))
                self.assertEqual(len(self.ctrl.transfer_queue.jobs), 1)
                phone.sendall(b'{"event":"drop_accepted","task":"P46"}\n')
                QTest.qWait(140)
                self.assertEqual(len(self.ctrl.transfer_queue.jobs), 1)
                confirm_details()
                request = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
                self.assertTrue(request["verify_adb"])
                self.assertEqual(request["path"], files[0]["uri"])
                self.assertNotIn("verify_adb", self.ctrl.transfer_queue.jobs[0])
                self.ctrl.transfer_queue.interrupt()
                self.assertEqual(json.loads(phone.recv(4096)), dict(action="drop", task="P46", decision="failed"))
                self.click("keyMouseInput")
                self.click("nav-files")
                self.assertFalse(link.focused)
                phone.sendall(b'{"event":"locked"}\n')
                QTest.qWait(80)
                self.assertFalse(link.running)

        def test_cast_decode_preference_and_shortcut_capture(self):
            self.win.resize(880, 620)
            self.device()
            self.click("card-mirror")
            self.click("screenSettings", wait=200)
            self.screenshot("cast-settings")
            self.assertFalse(self.item("castUnlock").isEnabled())
            state = dict(connected=True, device_id="aa", selection=3, cast_unlock="every", transport="lan")
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            self.ctrl.cast.sync(state, {})
            self.click("castUnlock")
            self.command.assert_called_once_with("cast_lock 3 auto")
            self.assertFalse(self.item("castUnlock").isEnabled())
            self.ctrl.cast.sync(state | {"cast_unlock": "auto"}, {})
            self.assertTrue(self.item("castUnlock").property("checked"))
            self.ctrl.setAudioMode("both")
            QTest.qWait(70)
            with patch("cast_controller.server_available", return_value=True):
                self.click("castAdbBoth")
            self.assertTrue(self.ctrl.cast.adbBoth)
            self.screenshot("cast-dual")
            self.click("castHardware")
            self.assertFalse(self.ctrl.cast.options.hardware)
            self.click("castSettingsKeys")
            self.click("castKey-home")
            QTest.keyClick(self.win, Qt.Key_W, Qt.AltModifier)
            self.assertIn("其他", self.item("castKeyHint").property("text"))
            QTest.keyClick(self.win, Qt.Key_R, Qt.AltModifier | Qt.ControlModifier)
            self.assertEqual(self.item("castKey-home").property("text"), "Ctrl+Alt+R")
            self.screenshot("cast-keys")
            self.click("castResetKeys")
            self.assertEqual(self.item("castKey-home").property("text"), "Alt+H")
            self.click("castSettingsWindow")
            self.assertFalse(self.item("castGlobalToggle").isEnabled())
            self.screenshot("cast-window")
            self.escape()
            self.click("nav-extend")
            self.click("screenSettings", wait=200)
            with patch("native_controller.QProcess.startDetached", return_value=(True, 1)) as run, \
                    patch("desktop_integration.display_settings_command", return_value=("settings", ["display"])):
                self.click("displaySettings")
                run.assert_called_once_with("settings", ["display"])

        def test_screen_abilities_follow_only_the_active_device_and_allow_stopping(self):
            self.device()
            self.ctrl._active_device = "aa0102030405"
            self.ctrl._selection = 8
            state = dict(connected=True, device_id="aa0102030405", selection=8, key_mouse_api=1,
                         multi_device=True, expand_api=2, transport="lan", peer="192.0.2.1")
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            self.ctrl.keyMouse.sync(state)
            self.ctrl.share.sync(state, {})
            def caps(**switches):
                self.ctrl.update(self.ctrl.connectionChanged,
                                 devices=[dict(name="手机", connected=True, switches=switches)])
                QTest.qWait(60)
            caps(keyboard=True, expand=False, cast=False, game=False)
            self.click("nav-mirror", wait=170)
            self.assertFalse(self.item("gameCast").isEnabled())
            self.assertFalse(self.item("beginScreen").isEnabled())
            self.assertFalse(self.item("castAppPicker").isEnabled())
            self.assertIn("不支持", self.item("screenDescription").property("text"))
            self.click("nav-extend", wait=180)
            self.assertTrue(self.item("mode-0").property("active"))
            self.assertTrue(self.item("beginScreen").isEnabled())
            self.assertFalse(self.item("mode-2").isEnabled())
            caps(keyboard=False, expand=True)
            self.assertFalse(self.item("mode-0").isEnabled())
            self.click("mode-1")
            self.assertTrue(self.item("beginScreen").isEnabled())
            self.ctrl.update(self.ctrl.screenChanged, expandActive=True, expandMode=1)
            caps(keyboard=False, expand=False)
            self.assertTrue(self.item("beginScreen").isEnabled())
            self.assertEqual(self.item("beginScreen").property("text"), "结束协同")

        def test_application_cast_and_game_modes(self):
            self.win.resize(880, 620)
            self.device()
            self.ctrl._active_device = "aa"
            self.ctrl._selection = 5
            state = dict(connected=True, device_id="aa", selection=5, cast_app_port=12345, transport="lan",
                         peer="192.0.2.1", recent_apps=["org.example.notes"])
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            self.ctrl.cast.sync(state, {})
            self.click("nav-mirror", wait=200)
            self.click("gameCast")
            self.screenshot("game-cast")
            self.click("beginScreen")
            self.assertTrue(json.loads(self.command.call_args.args[0].split(" ", 1)[1])["game"])
            self.ctrl.cast.clear()
            self.ctrl.cast.sync(state, {})
            self.click("gameCast")
            data = {key: dict(package=key, name=name, icon="") for key, name in
                    (("org.example.read", "阅读"), ("org.example.notes", "记事本"))}
            with patch("cast_controller.fetch_apps", return_value=data) as fetch:
                self.click("castAppPicker", wait=230)
                for _ in range(60):
                    if not self.ctrl.cast.busy:
                        break
                    QTest.qWait(15)
                fetch.assert_called_once_with("192.0.2.1", 12345)
            self.screenshot("cast-apps")
            self.item("castSearch").setProperty("text", "阅读")
            QTest.qWait(80)
            self.click("castApp-0")
            window = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
            self.assertEqual(window["app"], "org.example.read")
            with patch.object(self.ctrl.cast, "_open") as opened:
                self.ctrl.cast.sync(state, {"windows": [window]})
                self.ctrl.update(self.ctrl.screenChanged, castActive=True)
                self.assertFalse(self.item("gameCast").isEnabled())
                QTest.qWait(120)
                self.screenshot("cast-windows")
                self.click("showCast-1")
                self.assertEqual(opened.call_count, 2)
                self.click("stopCast-1")
                self.command.assert_called_with("window " + window["instance"] + " cast stop 1")

        def test_tray_verification_opens_main_and_uses_current_snapshot(self):
            area = QRect(0, 0, 800, 570)
            c = self.ctrl
            c._active_device, c._selection = "aa", 7
            state = dict(device_id="AA", connected=True, transport="lan", selection=7, multi_device=True,
                         file_ready=False, management_ready=True, verified_download_api=2)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            c.update(c.connectionChanged, connected=True, multiDevice=True, managementReady=True,
                     fileReady=False, verifiedDownloadReady=True, transport="lan", deviceName="测试设备")
            original = dict(name="样本.pdf", path="/storage/emulated/0/样本.pdf", is_dir=False)
            for replace in (True, False):
                main = self.win
                main.hide()
                c.trayRequested.emit(QRect(780, 570, 20, 20), area)
                QTest.qWait(110)
                self.win = next(win for win in self.app.topLevelWindows() if win.objectName() == "miniWindow" and win.isVisible())
                try:
                    c.update(c.recentChanged, recentFiles=[original])
                    QTest.qWait(60)
                    self.click("miniFile-0", wait=185)
                    self.assertFalse(self.win.isVisible())
                finally:
                    self.win = main
                self.assertTrue(main.isVisible())
                self.assertEqual(self.item("verifiedName").property("text"), original["name"])
                self.assertIn("无线调试", self.item("verifiedDescription").property("text"))
                if replace:
                    c.update(c.recentChanged, recentFiles=[dict(original, path="/storage/emulated/0/new.pdf")])
                self.command.assert_not_called()
                self.click("verifyAndRetry", wait=190)
                if replace:
                    self.command.assert_not_called()
            self.command.assert_called_once()
            req = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
            self.assertEqual(req["path"], original["path"])
            self.assertTrue(req["verify_adb"])

        def test_incoming_screen_request_review_stale_and_one_time_options(self):
            import time
            from screen_request import SNAPSHOT
            c = self.ctrl
            c._active_device, c._selection = "aabbccddeeff", 7
            state = dict(connected=True, multi_device=True, device_id="AABBCCDDEEFF", selection=7,
                         transport="lan", screen_request_api=1, expand_api=2)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            c.update(c.connectionChanged, connected=True, multiDevice=True, transport="lan", deviceName="客厅平板")
            c.share.sync(state, {})
            def publish(k):
                body = dict(mode="mirror", token=k*32, selection=7, device=state["device_id"],
                            expires=time.time_ns()//1_000_000 + 29000)
                (self.paths.runtime / SNAPSHOT).write_text(json.dumps(body))
                c.screenRequest.sync(state)
                QTest.qWait(120)
            publish("a")
            self.assertIn("镜像电脑屏幕", self.item("screenRequest").property("text"))
            self.click("screenRequest", wait=210)
            self.assertEqual(self.item("requestDevice").property("text"), "客厅平板")
            self.click("requestAudio")
            self.click("requestControl")
            publish("b")
            self.assertFalse(any(i.objectName() == "requestAccept" for i in self.items(self.win.contentItem())))
            self.win.hide()
            c.trayRequested.emit(QRect(780, 570, 20, 20), QRect(0, 0, 800, 570))
            QTest.qWait(100)
            main = self.win
            self.win = next(win for win in self.app.topLevelWindows() if win.objectName() == "miniWindow" and win.isVisible())
            try:
                self.click("miniScreenRequest", wait=210)
            finally:
                self.win = main
            self.assertTrue(main.isVisible())
            self.command.assert_not_called()
            for name in ("requestAudio", "requestControl"):
                self.assertFalse(self.item(name).property("checked"))
            self.click("requestControl")
            self.screenshot("screen-request")
            self.click("requestAccept")
            self.command.assert_called_once()
            command = self.command.call_args.args[0]
            self.assertTrue(command.startswith("screen_request " + "b"*32 + " expand start "))
            data = json.loads(command.split(" ", 4)[-1])
            self.assertEqual((data["mode"], data["primary"], data["control"], data["audio"]), (2, False, True, False))

        def test_content_sync_separates_local_switches_and_phone_requests(self):
            self.device()
            c = self.ctrl
            c._active_device, c._selection = "020304050607", 12
            state = dict(connected=True, multi_device=True, device_id=c._active_device, selection=12,
                         sync_request_api=1, phone_switches=dict(clipboard=False, handoff=False, notifications=True))
            path = self.paths.runtime / "oplus-connectd-state.json"
            path.write_text(json.dumps(state))
            c.update(c.connectionChanged, multiDevice=True, **c._device_list(True, c._active_device, {c._active_device: state}))
            c.update(c.preferencesChanged, appRelay=False, clipboardOn=True)
            c.phoneSync.sync(state)
            self.click("card-sync", wait=165)
            self.assertEqual(self.item("enableSync-handoff").property("text"), "开启电脑端")
            self.click("enableSync-handoff")
            self.assertTrue(c.appRelay)
            self.command.assert_not_called()
            self.assertEqual(self.item("enableSync-handoff").property("text"), "请求设备开启")
            self.screenshot("request-sync")
            self.click("enableSync-clipboard")
            self.command.assert_called_once_with("sync_request 12 clipboard")
            self.assertEqual(self.item("enableSync-clipboard").property("text"), "等待设备确认")
            self.assertFalse(self.item("enableSync-handoff").isEnabled())
            self.assertIn("未开启", self.item("phoneSwitch-clipboard").property("text"))
            state["phone_switches"]["clipboard"] = True
            c.update(c.connectionChanged, **c._device_list(True, c._active_device, {c._active_device: state}))
            c.phoneSync.sync(state)
            QTest.qWait(50)
            self.assertIn("已开启", self.item("phoneSwitch-clipboard").property("text"))
            self.assertTrue(self.item("enableSync-handoff").isEnabled())
            state["phone_switches"].update(interactive=False, notifications=False)
            c.update(c.connectionChanged, **c._device_list(True, c._active_device, {c._active_device: state}))
            c.phoneSync.sync(state)
            QTest.qWait(60)
            self.assertFalse(self.item("sync-notifications").isEnabled())
            self.assertIn("不支持", self.item("phoneSwitch-notifications").property("text"))

        def test_device_battery_and_switches_follow_selection(self):
            self.device()
            c = self.ctrl
            online = {"aa": dict(battery=dict(level=76, charging=True), phone_switches=dict(new=False)),
                      "bb": dict(battery=dict(level=0, charging=False), phone_switches=dict(new=True))}
            for target, level, label in [("aa", "充电中 76%", "设备未开启"), ("bb", "0%", "设备已开启")]:
                c.update(c.connectionChanged, onlineCount=2, **c._device_list(True, target, online))
                QTest.qWait(100)
                self.assertIn(level, self.item("deviceStatus-0").property("text"))
                self.click("card-sync", wait=180)
                self.assertIn(label, self.item("phoneSwitch-new").property("text"))
                self.escape()
                QTest.qWait(160)

        def test_tray_window_while_main_window_hidden(self):
            self.win.hide()
            self.device()
            area = QRect(0, 0, 800, 570)
            self.ctrl.trayRequested.emit(QRect(780, 570, 20, 20), area)
            QTest.qWait(100)
            main = self.win
            self.win = next(win for win in self.app.topLevelWindows() if win.objectName() == "miniWindow" and win.isVisible())
            try:
                self.ctrl.update(self.ctrl.recentChanged, recentFiles=[
                    {"name": name, "path": "/" + name} for name in ("a.txt", "b.pdf", "c.mp4")])
                QTest.qWait(100)
                self.assertTrue(area.contains(self.win.geometry()))
                self.assertFalse(self.item("miniMode-2").isEnabled())
                self.click("miniFile-1")
                self.command.assert_called_once_with("get /b.pdf")
                self.ctrl.update(self.ctrl.connectionChanged, fileReady=False, managementReady=True)
                QTest.qWait(60)
                self.assertIn("文件传输尚未就绪", self.item("miniRecentHint").property("text"))
                self.assertFalse(any(item.objectName().startswith("miniFile-")
                                     for item in self.items(self.win.contentItem())))
                self.ctrl.update(self.ctrl.connectionChanged, managementReady=False)
                self.assertIn("允许文件访问", self.item("miniRecentHint").property("text"))
                self.ctrl.update(self.ctrl.connectionChanged, managementReady=True)
                self.click("miniFiles")
            finally:
                self.win = main
            self.assertTrue(main.isVisible())
            self.assertEqual(main.property("section"), "files")

        def test_add_second_phone_select_and_remove(self):
            self.win.resize(880, 620)
            self.ctrl._targets = ["AA", "BB"]
            self.ctrl._active_device = "aa"
            self.ctrl.update(self.ctrl.connectionChanged, connected=True, multiDevice=True, onlineCount=2,
                             running=True, hasPaired=True, transport="usb", deviceName="测试手机",
                             devices=[{"name": "测试手机", "connected": True},
                                      {"name": "平板", "connected": True, "tablet": True}])
            QTest.qWait(300)
            self.screenshot("devices")
            self.click("useDevice-1")
            self.command.assert_called_once_with("select BB")
            self.click("addDevice", wait=200)
            self.ctrl.update(self.ctrl.accountChanged, accountLoggedIn=True)
            self.ctrl.update(self.ctrl.connectionChanged, usbChoices=["平板 · 0123"])
            self.ctrl._usb_serials = ["mock0123"]
            self.click("usbTab")
            self.assertIn("手机或平板上确认", self.item("usbInstructions").property("text"))
            self.assertFalse(any(item.objectName() == "usbManualConnect"
                                 for item in self.items(self.win.contentItem())))
            self.screenshot("usb")
            self.click("usbConnect")
            self.command.assert_called_with("connect usb mock0123")
            self.ctrl.update(self.ctrl.connectionChanged, connecting=True, connectionHint="请在手机上确认连接")
            self.assertFalse(self.item("usbConnect").isEnabled())
            self.ctrl.update(self.ctrl.connectionChanged, connecting=False, connectionHint="")
            self.escape()
            self.click("disconnect-1", wait=200)
            self.click("confirmAction")
            self.command.assert_called_with("peer BB disconnect")
            self.ctrl.update(self.ctrl.connectionChanged, onlineCount=1, devices=[
                {"name": "测试手机", "connected": True}, {"name": "平板", "connected": False}])
            QTest.qWait(180)
            self.click("moreDevice-1")
            self.click("menu-delete", wait=170)
            self.click("confirmAction")
            self.command.assert_called_with("forget BB")

        def test_edit_review_keeps_conflicting_versions_and_revokes_old_confirmation(self):
            self.device()
            c = self.ctrl
            c._active_device, c._selection, c._tracked = "aa", 3, True
            c._ready_peers = {"aa"}
            c.update(c.connectionChanged, managementReady=True, multiDevice=True)
            state = dict(device_id="AA", connected=True, file_ready=True, selection=3, multi_device=True,
                         transfer_api=1, file_watch_api=1)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            self.click("card-files")
            path = self.paths.downloads / "项目说明 (1).txt"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"local")
            remote = "/storage/emulated/0/Documents/项目说明.txt"
            sender = self.enterContext(patch.object(c, "write_file_request", return_value=True))
            self.command.reset_mock()
            self.assertTrue(c.watch_local_edit(path, remote))
            def update(size):
                req = sender.call_args.args[0]
                info = dict(filePath=remote, fileType="unknown", fileSize=size, lastModifyDate="2027/01/01 17:11:00")
                c.editChecks.handle(req["sessionId"], dict(api=req["api"], deviceId="AA", statusCode=200,
                                                          result={"result":[info]}))
                QTest.qWait(110)
            update(37)
            self.click("editResolve",wait=180)
            self.screenshot("edit-review")
            self.click("editReplace")
            self.assertEqual(self.item("editReplace").property("text"), "确认覆盖")
            self.assertFalse(self.item("editReplace").isEnabled())
            self.click("editReplace", wait=720)
            self.assertTrue(self.item("editReplace").isEnabled())
            self.screenshot("edit-confirm")
            self.assertEqual(sender.call_count, 1)
            self.command.assert_not_called()
            self.click("editReplace",wait=170)
            self.command.assert_not_called()
            update(38)
            self.click("editResolve",wait=180)
            self.assertEqual(self.item("editReplace").property("text"), "使用电脑版本")
            self.click("editKeepLocal",wait=180)
            self.command.assert_not_called()
            self.assertFalse(c.watched_edits)
            self.assertEqual(path.read_bytes(),b"local")

        def test_edit_conflict_on_independent_channel_requires_new_single_download_consent(self):
            self.device()
            c = self.ctrl
            c._active_device, c._selection, c._tracked = "aa", 3, False
            c._ready_peers = set()
            c._upload_peers = {"aa"}
            c.update(c.connectionChanged, fileReady=False, managementReady=True, multiDevice=True,
                     independentUpload=True, verifiedDownloadReady=True, transport="lan")
            state = dict(device_id="AA", connected=True, file_ready=False, selection=3, multi_device=True,
                         transport="lan", upload_api=1, verified_download_api=2, management_ready=True,
                         file_watch_api=1, edit_guard_api=1)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            self.click("card-files")
            path = self.paths.downloads / "说明.txt"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"local")
            remote = "/storage/emulated/0/Documents/说明.txt"
            sender = self.enterContext(patch.object(c, "write_file_request", return_value=True))
            self.command.reset_mock()
            self.assertTrue(c.watch_local_edit(path, remote))
            req = sender.call_args.args[0]
            info = dict(filePath=remote, fileType="unknown", fileSize=16, lastModifyDate="2027/01/01 17:11:00")
            c.editChecks.handle(req["sessionId"], dict(api=req["api"], deviceId="AA", statusCode=0,
                                                      result={"result":[info]}))
            QTest.qWait(100)
            self.click("editResolve", wait=180)
            self.click("editKeepPhone", wait=180)
            self.assertIn("仅限本次", self.item("verifiedDescription").property("text"))
            self.assertEqual(self.item("verifiedName").property("text"), "说明.txt")
            self.command.assert_not_called()
            self.click("verifyAndRetry", wait=150)
            body = json.loads(self.command.call_args.args[0].removeprefix("transfer "))
            self.assertEqual((body["path"], body["op"], body["verify_adb"]), (remote, "get", True))
            self.assertNotIn("verify_adb", c.transfer_queue.path.read_text())
            self.assertTrue(c.editChecks.issues)
            self.assertEqual(path.read_bytes(), b"local")

        def test_save_album_never_targets_a_cover_or_a_whole_directory(self):
            from native_backend import normalize_file_response, PHONE_ROOT
            self.device()
            c = self.ctrl
            c._active_device, c._selection, c._tracked = "aa", 3, True
            c._ready_peers = c._album_peers = {"aa"}
            c.update(c.connectionChanged, managementReady=True, multiDevice=True, albumDownloadReady=True)
            state = dict(device_id="AA", connected=True, file_ready=True, selection=3, multi_device=True,
                         transfer_api=1, album_download_api=1)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            self.click("card-files")
            self.click("category-1")
            source = [dict(bucketName=name,count=count,key=key,coverPath=PHONE_ROOT+"/"+key+"photo.jpg")
                      for name,key,count in [("相机","DCIM/Camera/",403),("截图","Pictures/Screenshots/",57)]]
            rows = normalize_file_response({"result":{"data":source}}, PHONE_ROOT)
            c.describe_files(rows)
            c.update(c.filesChanged, files=rows, loading=False, fileHint="共 2 项")
            QTest.qWait(100)
            self.click("entry-0")
            self.assertEqual(self.item("download").property("text"),"保存相册")
            self.assertTrue(self.item("download").isEnabled())
            self.screenshot("save-album")
            self.command.reset_mock()
            self.click("download")
            self.command.assert_called_once()
            req=json.loads(self.command.call_args.args[0].removeprefix("transfer "))
            self.assertEqual((req["op"],req["target"],req["path"]),
                             ("get_album","DCIM/Camera/",PHONE_ROOT+"/DCIM/Camera"))
            c.update(c.connectionChanged,albumDownloadReady=False,fileReady=False,
                     verifiedDownloadReady=True,verifiedFolderReady=True)
            QTest.qWait(70)
            self.assertFalse(self.item("download").isEnabled())
            self.assertNotIn("验证", self.item("download").property("text"))

        def test_album_directory_review_is_explicit_and_cannot_be_reused_after_cancellation(self):
            from native_backend import normalize_file_response, PHONE_ROOT
            self.device()
            c = self.ctrl
            c._active_device, c._selection = "aa", 4
            c.update(c.connectionChanged,managementReady=True,multiDevice=True)
            state = dict(device_id="AA",connected=True,file_ready=True,selection=4,multi_device=True)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            self.click("card-files")
            self.click("category-1")
            top = PHONE_ROOT+"/Pictures/"
            source = [dict(bucketName=name,count=53,key="Pictures/"+key+"/",coverPath=top+key+"/photo.png")
                      for name,key in [("冬日旅行","冬日旅行"),("截图","Screenshots")]]
            rows = normalize_file_response({"result":{"data":source}},PHONE_ROOT)
            c.describe_files(rows)
            c.update(c.filesChanged, files=rows,loading=False,fileHint="共 2 项")
            QTest.qWait(100)
            self.click("entry-1")
            self.assertFalse(self.item("deleteSelection").isEnabled())
            self.click("entry-0")
            sender = self.enterContext(patch.object(c,"write_file_request",return_value=True))
            def respond():
                request = sender.call_args.args[0]
                self.assertEqual(request["api"], "file.info.search")
                self.assertEqual(request["body"]["list"],[top+"冬日旅行"])
                v = dict(filePath=top+"冬日旅行",fileType="files",folderItem=64,fileSize=4096,
                         lastModifyDate="2027/01/01 18:03:45")
                c.albumFolders.handle(request["sessionId"],dict(api=request["api"],statusCode=200,deviceId="aa",
                                                          result={"result":[v]}))
                QTest.qWait(160)
            self.click("deleteSelection", wait=190)
            respond()
            self.assertFalse(self.item("submitAlbumFolder").isEnabled())
            self.assertIn("隐藏文件",self.item("albumFolderScope").property("text"))
            self.click("albumFolderConsent")
            self.assertTrue(self.item("submitAlbumFolder").isEnabled())
            self.screenshot("album-directory")
            self.click("submitAlbumFolder")
            self.escape()
            respond()
            self.assertFalse(c.fileBusy or c.albumFolders.ready)
            self.assertEqual(sender.call_count,2)
            self.click("entry-0",button=Qt.RightButton)
            self.click("menu-rename",wait=170)
            respond()
            self.assertEqual(self.item("albumNewName").property("text"), "冬日旅行")
            self.item("albumNewName").setProperty("text","旅途")
            self.click("albumFolderConsent")
            self.click("submitAlbumFolder")
            respond()
            self.assertTrue(c.fileBusy)
            op = sender.call_args.args[0]
            self.assertEqual(op["api"], "file.operate")
            self.assertEqual(op["body"]["targetFileInfo"],dict(displayName="旅途"))

        def test_dragging_completed_phone_copies_and_copying_from_history(self):
            from PySide6.QtCore import QPoint
            self.device()
            self.ctrl._active_device = "aa"
            self.ctrl._tracked = True
            self.ctrl._ready_peers = {"aa"}
            self.ctrl.update(self.ctrl.connectionChanged, managementReady=True)
            (self.paths.runtime / "oplus-connectd-state.json").write_text('{"connected":true,"device_id":"AA"}')
            self.click("card-files")
            self.click("category-0")
            self.ctrl.update(self.ctrl.filesChanged, loading=False, files=[dict(name="测试.txt", is_dir=False, typeLabel="TXT",
                path="/storage/emulated/0/测试.txt", sizeLabel="4 B", size=4, bucket="", modified="")])
            QTest.qWait(100)
            self.paths.downloads.mkdir(exist_ok=True)
            destination = self.paths.downloads / "测试.txt"
            destination.write_text("data")
            self.ctrl.downloadFiles([0])
            job = self.ctrl.transfer_queue.jobs[0]
            report = dict(id=job["id"], device="aa", state="done", saved="测试.txt", bytes=4, total=4)
            (self.paths.runtime / f"transfer-{job['id']}.json").write_text(json.dumps(report))
            self.ctrl.transfer_queue.tick()
            QTest.qWait(80)
            export = self.enterContext(patch.object(self.ctrl.desktopFiles, "_send", return_value=True))
            def drag(name):
                p = self.center(name)
                QTest.mousePress(self.win, Qt.LeftButton, Qt.NoModifier, p)
                QTest.mouseMove(self.win, p + QPoint(32, 0), 30)
                QTest.mouseRelease(self.win, Qt.LeftButton, Qt.NoModifier, p + QPoint(32, 0))
                QTest.qWait(110)
                export.assert_called_once_with(self.win, [destination], "drag")
                export.reset_mock()
            drag("entry-0")
            self.click("entry-0", button=Qt.RightButton)
            self.click("menu-copyLocal")
            export.assert_called_once_with(self.win, [destination], "copy")
            export.reset_mock()
            self.click("clearSelection")
            self.click("showTransfers", wait=200)
            drag("dragSaved-0")
            self.click("copyTransfer-0")
            export.assert_called_once_with(self.win, [destination], "copy")

        def test_file_dialog_preview_and_task_controls(self):
            from PySide6.QtGui import QImage
            self.device()
            self.ctrl._active_device = "aa"
            (self.paths.runtime / "oplus-connectd-state.json").write_text('{"connected":true,"device_id":"AA"}')
            self.click("card-files")
            self.click("category-0")
            self.ctrl.update(self.ctrl.filesChanged, files=[dict(name="草稿.txt", is_dir=False, typeLabel="txt",
                path="/storage/emulated/0/草稿.txt", sizeLabel="23 B", bucket="", modified="")])
            QTest.qWait(120)
            with patch.object(self.ctrl, "write_file_request", return_value=True) as write:
                self.click("entry-0", button=Qt.RightButton)
                self.click("menu-delete", wait=165)
                self.escape()
                write.assert_not_called()
                self.click("clearSelection")
                self.click("newFolder", wait=170)
                self.item("operationInput").setProperty("text", "测试目录")
                self.click("applyFileAction")
                self.assertEqual(write.call_args.args[0]["body"]["targetFileInfo"], {"displayName": "测试目录"})
                self.ctrl.workspace.reset()
                self.ctrl.update(self.ctrl.filesChanged, loading=False)
            self.ctrl.previewReady.emit("text", "草稿.txt", "", "<b>示例</b>")
            QTest.qWait(170)
            self.assertEqual(self.item("previewText").property("text"), "<b>示例</b>")
            self.escape()
            image = QImage(40, 20, QImage.Format_ARGB32)
            image.fill(Qt.red)
            path = self.paths.runtime / "photo.png"
            self.assertTrue(image.save(str(path)))
            self.ctrl.previewReady.emit("image", path.name, QUrl.fromLocalFile(str(path)).toString(), "")
            QTest.qWait(260)
            self.assertEqual(self.item("previewImage").property("source").toLocalFile(), str(path))
            self.assert_image_rendered("previewImage")
            self.click("rotatePreview")
            pic, box = self.item("previewImage"), self.item("previewViewport")
            self.assertEqual(pic.rotation(), 90)
            self.assertAlmostEqual(pic.width(), box.height())
            self.item("zoomPreview").setProperty("value", 2)
            self.assertAlmostEqual(pic.height(), box.width() * 2)
            self.escape()
            self.ctrl.thumbnails.enabled = True
            self.ctrl.update(self.ctrl.filesChanged, files=[dict(name="photo.png", is_dir=False, typeLabel="PNG",
                path="/storage/emulated/0/DCIM/photo.png", sizeLabel="88 B", bucket="", modified="")])
            QTest.qWait(140)
            [session] = self.ctrl.thumbnails.pending
            self.ctrl.thumbnails.handle(session, dict(deviceId="AA", api="linux.thumbnail",
                                                      image=base64.b64encode(path.read_bytes()).decode()))
            QTest.qWait(150)
            self.assertEqual(self.item("file-icon-0").property("source").scheme(), "data")
            self.assert_image_rendered("file-icon-0")
            self.ctrl._tracked = True
            self.ctrl._ready_peers.add("aa")
            self.ctrl.transfer_queue.add("导入", [path])
            QTest.qWait(80)
            self.click("showTransfers", wait=180)
            self.screenshot("transfers")
            self.click("transferButton-0")
            self.assertTrue(self.command.call_args.args[0].startswith("cancel_transfer "))
            self.escape()

        def test_explicit_file_certificate_confirmation(self):
            self.device()
            self.ctrl._active_device = "aa"
            self.ctrl._tracked = True
            self.ctrl._ready_peers.add("aa")
            (self.paths.runtime / "oplus-connectd-state.json").write_text('{"connected":true,"device_id":"AA"}')
            self.click("card-files")
            queue = self.ctrl.transfer_queue
            queue.add("下载", ["/storage/emulated/0/样本.txt"])
            job = queue.jobs[0]
            (self.paths.runtime / ("transfer-" + job["id"] + ".json")).write_text(json.dumps(
                dict(id=job["id"], device="aa", state="unverified", bytes=0, total=0)))
            queue.tick()
            self.click("showTransfers", wait=180)
            self.command.reset_mock()
            self.click("transferButton-0", wait=160)
            self.screenshot("verify")
            self.escape()
            self.command.assert_not_called()
            self.click("transferButton-0", wait=160)
            self.click("verifyAndRetry")
            command = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
            self.assertIs(command["verify_adb"], True)
            self.assertEqual(command["path"], job["path"])
            self.escape()

        @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg to generate silent local media")
        def test_local_media_preview(self):
            for kind, filename, stream in [("video", "sample.mp4", "color=c=navy:s=160x120:r=10"),
                                            ("audio", "silent.wav", "anullsrc=cl=mono:r=16000")]:
                path = self.paths.runtime / filename
                subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", stream, "-t", "2", str(path)],
                               check=True, timeout=8)
                self.ctrl.previewReady.emit(kind, path.name, QUrl.fromLocalFile(str(path)).toString(), "")
                QTest.qWait(400)
                self.assertGreater(self.item("mediaPreview").property("duration"), 1000)
                self.assertEqual(self.item("mediaPreview").property("hasVideo"), kind == "video")
                if kind == "video":
                    point = self.center("softwarePreview")
                    for _ in range(40):
                        color = self.win.grabWindow().pixelColor(point)
                        if color.blue() > 90 and max(color.red(), color.green()) < 30:
                            break
                        QTest.qWait(40)
                    self.assertGreater(color.blue(), 90)
                    self.assertLess(max(color.red(), color.green()), 30)
                self.click("mediaMute")
                self.assertEqual(self.item("mediaMute").property("text"), "取消静音")
                self.escape()
                QTest.qWait(200)

        @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg to generate silent local media")
        def test_phone_video_play_and_seek_without_full_transfer(self):
            import http.server
            import socket
            import threading
            self.device()
            path = self.paths.runtime / "sample.mp4"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=20",
                            "-t", "15", "-movflags", "faststart", "-g", "10", str(path)], check=True, timeout=12)
            media, requests = path.read_bytes(), []
            route = "/" + "3" * 32 + "/clip.mp4"

            class Preview(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    if self.path != route:
                        return self.send_error(404)
                    value = self.headers.get("Range", "bytes=0-")
                    start = int(value.removeprefix("bytes=").split("-")[0])
                    requests.append((self.path, start, self.headers.get("Origin")))
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(media)-1}/{len(media)}")
                    self.send_header("Content-Length", str(len(media)-start))
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    try:
                        self.wfile.write(media[start:])
                    except OSError:
                        pass

            server = self.enterContext(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Preview))
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            c = self.ctrl
            state = dict(device_id="AA", connected=True, multi_device=True, selection=11,
                         management_ready=True, file_ready=False, video_preview_api=1)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            c.update(c.connectionChanged, managementReady=True, fileReady=False, multiDevice=True)
            c._active_device, c._selection = "aa", 11
            c.phoneVideo.sync(state)
            c.update(c.filesChanged, files=[dict(name="录屏.mp4", size=len(media), is_dir=False,
                                                path="/storage/emulated/0/DCIM/录屏.mp4")])
            c.openEntry(0)
            QTest.qWait(170)
            self.assertIn("读取", self.item("phoneVideoHint").property("text"))
            c.phoneVideo.timeout.timeout.emit()
            QTest.qWait(80)
            self.click("retryPhoneVideo")
            req = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
            client = self.enterContext(socket.socket(socket.AF_UNIX))
            client.settimeout(1)
            client.connect(str(self.paths.runtime / ("video-" + req["key"] + ".sock")))
            client.sendall((json.dumps(dict(port=server.server_port, path=route))+"\n").encode())
            QTest.qWait(400)
            view = self.item("mediaPreview")
            for _ in range(60):
                if view.property("hasVideo") and view.property("duration") > 14000: break
                QTest.qWait(50)
            self.assertTrue(view.property("hasVideo"))
            self.assertTrue(view.property("seekable"))
            self.assertTrue(requests, "player did not read the private route")
            self.assertEqual(requests[0], (route, 0, None))
            seek = self.item("mediaSeek")
            seek.setProperty("value", 10000)
            seek.moved.emit()
            QTest.qWait(300)
            self.assertGreaterEqual(view.property("position"), 9400)
            # Decoder metadata and a changing playback clock do not prove the
            # software scene graph actually renders the requested frame.
            screen = self.item("softwarePreview")
            point = self.center("softwarePreview")
            frame = self.win.grabWindow()
            colors = [frame.pixelColor(x, point.y()) for x in range(
                point.x() - int(screen.width() / 3), point.x() + int(screen.width() / 3), 8)]
            self.assertTrue(any(c.red() > 180 and c.green() < 60 for c in colors))
            self.assertTrue(any(c.green() > 180 and c.red() < 60 for c in colors))
            self.assertTrue(any(c.blue() > 180 and c.green() < 60 for c in colors))
            self.screenshot("video-stream")
            self.escape()
            QTest.qWait(150)
            self.assertFalse(c.phoneVideo.url)
            self.assertFalse(c.transfer_queue.jobs)
            self.assertFalse(client.recv(64))

        def test_management_remains_available_while_transfers_initialize(self):
            self.win.resize(880, 620)
            self.device()
            self.ctrl.update(self.ctrl.connectionChanged, fileReady=False, managementReady=True)
            self.click("card-files")
            self.click("category-0")
            self.assertTrue(self.item("category-1001").isEnabled())
            self.assertFalse(self.item("import").isEnabled())
            self.assertIn("传输", self.item("transferPendingHint").property("text"))
            self.ctrl.update(self.ctrl.filesChanged, files=[
                dict(name="报告.txt", path="/报告.txt", is_dir=False, typeLabel="TXT",
                     modified="", bucket="", sizeLabel="16 B")], fileHint="共 1 项")
            QTest.qWait(90)
            self.click("entry-0")
            self.assertFalse(self.item("download").isEnabled())
            self.screenshot("management")
            self.ctrl.update(self.ctrl.connectionChanged, fileReady=True)
            QTest.qWait(70)
            self.assertTrue(self.item("download").isEnabled())
            self.click("clearSelection")
            self.assertTrue(self.item("import").isEnabled())

        def test_management_upload_and_drop_independent_of_full_transfer(self):
            self.win.resize(880, 620)
            self.device()
            state = dict(device_id="AA", connected=True, transport="lan", selection=5, multi_device=True,
                         file_ready=False, management_ready=True, verified_download_api=2, upload_api=1)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            with patch.object(NativePaths, "backend_available", return_value=True):
                self.ctrl.poll()
            self.command.reset_mock()
            self.click("card-files")
            self.click("category-0")
            self.assertTrue(self.item("import").isEnabled())
            self.assertIn("可发送", self.item("transferPendingHint").property("text"))
            self.assertFalse(self.ctrl.fileReady)
            self.screenshot("upload-management")
            src = self.paths.config / "电脑文件.txt"
            src.write_text("test")
            self.assertTrue(self.ctrl.beginDrop())
            self.assertTrue(self.ctrl.finishDrop([QUrl.fromLocalFile(str(src))], self.ctrl.remotePath))
            self.click("showTransfers", wait=170)
            self.assertEqual(self.item("transferButton-0").property("text"),"取消")
            req = json.loads(self.command.call_args.args[0].split(" ",1)[1])
            self.assertEqual((req["op"],req["device"],req["path"]),("push","aa",str(src)))
            self.assertNotIn("verify_adb",req)

        def test_single_file_editor_and_preview_confirm_purpose_before_dispatch(self):
            self.win.resize(880,620)
            self.device()
            state = dict(device_id="AA", connected=True, transport="lan", selection=5, multi_device=True,
                         file_ready=False, management_ready=True, verified_download_api=2, upload_api=1)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            with patch.object(NativePaths, "backend_available", return_value=True):
                self.ctrl.poll()
            self.command.reset_mock()
            self.click("card-files")
            self.click("category-0")
            file = dict(name="小组计划.txt", path="/storage/emulated/0/小组计划.txt", is_dir=False,
                        typeLabel="TXT", modified="", bucket="", sizeLabel="16 B")
            self.ctrl.update(self.ctrl.filesChanged, files=[file], loading=False)
            QTest.qWait(90)
            self.click("entry-0")
            QTest.mouseDClick(self.win, Qt.LeftButton, Qt.NoModifier, self.center("entry-0"))
            QTest.qWait(200)
            self.assertEqual(self.item("verifyAndRetry").property("text"), "允许并预览")
            self.assertIn("副本", self.item("verifiedDescription").property("text"))
            self.escape()
            self.click("entry-0")
            self.click("editSelection", wait=200)
            self.assertIn("自动覆盖", self.item("verifiedDescription").property("text"))
            self.assertEqual(self.item("verifyAndRetry").property("text"), "允许并编辑")
            self.screenshot("verified-edit")
            self.command.assert_not_called()
            self.click("verifyAndRetry")
            self.command.assert_called_once()
            req = json.loads(self.command.call_args.args[0].split(" ",1)[1])
            self.assertEqual((req["op"],req["verify_adb"],req["path"]),("get",True,file["path"]))
            self.assertEqual(self.ctrl.transfer_queue.jobs[0]["action"],"编辑")

        def test_search_single_verification_rejects_result_replacement(self):
            self.device()
            state = dict(device_id="AA", connected=True, transport="lan", selection=5, multi_device=True,
                         file_ready=False, management_ready=True, verified_download_api=2)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            with patch.object(NativePaths, "backend_available", return_value=True):
                self.ctrl.poll()
            self.command.reset_mock()
            self.click("openSearch")
            self.item("sideQuery").setProperty("text", "上次旅行的照片")
            with patch.object(self.ctrl, "write_file_request", return_value=True) as wire:
                self.click("side-ai")
            req = wire.call_args.args[0]
            def feed(name):
                path = "/storage/emulated/0/DCIM/" + name
                self.ctrl.search.handle(dict(api="push.ai.search",deviceId="aa",
                    result=dict(queryId=req["body"]["queryId"],flag=2,result=[
                        dict(dataType="PICTURE", originMetadata=dict(absolutePath=path))])))
                QTest.qWait(95)
            feed("一.jpg")
            self.click("searchResult-0",wait=180)
            self.assertEqual(self.item("verifiedName").property("text"),"一.jpg")
            feed("二.jpg")
            self.click("verifyAndRetry")
            self.command.assert_not_called()
            self.click("searchResult-0",wait=180)
            self.click("verifyAndRetry")
            command = json.loads(self.command.call_args.args[0].split(" ",1)[1])
            self.assertTrue(command["verify_adb"] and command["path"].endswith("/二.jpg"))

        def test_single_file_verification_binds_the_visible_selection(self):
            self.win.resize(880, 620)
            self.device()
            self.ctrl._active_device = "aa"
            self.ctrl._selection = 5
            self.ctrl.update(self.ctrl.connectionChanged, fileReady=False, managementReady=True, multiDevice=True,
                             verifiedDownloadReady=True, transport="lan")
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(
                dict(device_id="AA", connected=True, transport="lan", selection=5, multi_device=True,
                     file_ready=False, management_ready=True, verified_download_api=1)))
            self.click("card-files")
            self.click("category-0")
            file = dict(name="报告.txt", path="/storage/emulated/0/报告.txt", is_dir=False,
                        typeLabel="TXT", modified="", bucket="", sizeLabel="16 B")
            self.ctrl.update(self.ctrl.filesChanged, files=[file], loading=False)
            QTest.qWait(90)
            self.click("entry-0")
            self.assertEqual(self.item("download").property("text"), "验证并下载")
            self.click("download", wait=160)
            self.assertEqual(self.item("verifyAndRetry").property("text"), "允许并下载")
            self.screenshot("verified-file")
            self.escape()
            self.command.assert_not_called()
            self.click("download", wait=160)
            self.click("verifyAndRetry")
            self.command.assert_called_once()
            req = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
            self.assertEqual((req["device"], req["op"], req["path"]), ("aa", "get", file["path"]))
            self.assertIs(req["verify_adb"], True)
            self.assertFalse(self.ctrl.fileReady)

        def test_verified_usb_folder_confirmation_requires_visible_folder_and_version_two(self):
            self.win.resize(880, 620)
            self.device()
            self.ctrl._active_device = "aa"
            self.ctrl._selection = 5
            self.ctrl.update(self.ctrl.connectionChanged, fileReady=False, managementReady=True, multiDevice=True,
                             verifiedDownloadReady=True, transport="usb")
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(
                dict(device_id="AA", connected=True, transport="usb", selection=5, multi_device=True,
                     file_ready=False, management_ready=True, verified_download_api=2)))
            self.click("card-files")
            self.click("category-0")
            folder = dict(name="夏日相册", path="/storage/emulated/0/夏日相册", is_dir=True,
                          typeLabel="文件夹", modified="", bucket="", sizeLabel="")
            self.ctrl.update(self.ctrl.filesChanged, files=[folder], loading=False)
            QTest.qWait(90)
            self.click("entry-0")
            self.assertFalse(self.item("download").isEnabled())
            self.ctrl.update(self.ctrl.connectionChanged, verifiedFolderReady=True)
            self.click("download", wait=160)
            self.assertEqual(self.item("verifiedName").property("text"), folder["name"])
            description = self.item("verifiedDescription").property("text")
            self.assertIn("USB", description)
            self.assertIn("全部子项", description)
            self.screenshot("verified-folder")
            self.click("verifyAndRetry")
            self.command.assert_called_once()
            req = json.loads(self.command.call_args.args[0].split(" ", 1)[1])
            self.assertEqual((req["folder"], req["verify_adb"], req["path"]), (True, True, folder["path"]))

        def test_note_search_rejects_replaced_account_and_opens_only_once(self):
            import time
            session = dict(token="synthetic", expirationDate=time.time() + 1000)
            self.ctrl.account_store.save_session(session)
            self.ctrl._sync_account_state()
            record = dict(note=dict(recordId="123", rawTitle="行程", rawText="海边旅行计划"),
                          dataTypeExtra=dict(fileName="海边旅行.pdf", url="synthetic.pdf"))
            with patch("notes_search.search_page", return_value=([record], False)) as fetch:
                self.click("openSearch")
                self.item("sideQuery").setProperty("text", "旅行")
                self.click("side-notes")
                self.assertEqual(fetch.call_args.args[1], "notes")
                self.assertEqual(fetch.call_args.args[5], 0)
                self.item("searchPeriod").forceActiveFocus()
                QTest.keyClick(self.win, Qt.Key_Down)
                QTest.qWait(80)
                self.assertAlmostEqual(fetch.call_args.args[5] / 1000, time.time() - 7 * 86400, delta=5)
                self.click("noteAttachments")
                for _ in range(50):
                    if not self.ctrl.noteSearch.busy:
                        break
                    QTest.qWait(20)
                self.assertEqual(fetch.call_args.args[1], "attachments")
                self.assertGreater(fetch.call_args.args[5], 0)
                self.assertTrue(self.ctrl.noteSearch.results, self.ctrl.noteSearch.hint)
                self.assertTrue(self.ctrl.noteSearch.results[0]["downloadable"])
                self.screenshot("note-search")
                from PySide6.QtCore import QSignalBlocker
                with QSignalBlocker(self.ctrl):  # Opening the online editor is outside this offline test.
                    self.click("openNote-0")
                self.assertEqual(json.loads(self.ctrl.notesBridge.takeSearchResult()), record)
                self.assertFalse(self.ctrl.notesBridge.takeSearchResult())
                self.ctrl.account_store.save_session(dict(session, token="new"))
                self.ctrl._sync_account_state()
                self.assertFalse(self.ctrl.noteSearch.results)

        def test_note_thumbnail_displays_only_for_current_query_and_clears_on_logout(self):
            import time
            import threading
            from PySide6.QtGui import QImage
            from PySide6.QtCore import QBuffer, QIODevice
            self.ctrl.account_store.save_session(dict(token="test", expirationDate=time.time() + 1000))
            self.ctrl._sync_account_state()
            def record(n):
                return dict(note=dict(recordId=str(n), rawTitle="旅行照片", rawText="旅行计划",
                                      attachments=[dict(url=f"photo/{n}.jpg")]))
            def image_data(color):
                buffer = QBuffer()
                buffer.open(QIODevice.WriteOnly)
                image = QImage(40, 40, QImage.Format_RGB32)
                image.fill(color)
                image.save(buffer, "PNG")
                return "data:image/png;base64," + bytes(buffer.data().toBase64()).decode()
            old, new = image_data(0xcc5040), image_data(0x258bba)
            released = threading.Event()
            started = threading.Event()
            self.addCleanup(released.set)
            def fetch(session, source):
                if source[0] == "photo/1.jpg":
                    started.set()
                    released.wait(5)
                    return old
                return new
            search = self.ctrl.noteSearch
            with patch("notes_search.search_page", side_effect=[([record(1)], False), ([record(2)], False)]), \
                    patch("note_thumbnails.fetch", side_effect=fetch) as load:
                self.click("openSearch")
                self.item("sideQuery").setProperty("text", "旅行")
                self.click("side-notes")
                for _ in range(100):
                    QTest.qWait(15)
                    if started.is_set():
                        break
                self.assertTrue(started.is_set())
                search.start("notes", "计划")
                for _ in range(100):
                    QTest.qWait(15)
                    if search.results:
                        break
                self.assertIn("<b>计划</b>", search.results[0]["markedDetail"])
                released.set()
                for _ in range(100):
                    QTest.qWait(15)
                    if self.item("noteIcon-0").property("thumb") == new:
                        break
                self.assertEqual(self.item("noteIcon-0").property("thumb"), new)
                self.assertEqual(load.call_count, 2)
                self.screenshot("note-thumbnail")
                self.ctrl.account_store.clear_session()
                self.ctrl._sync_account_state()
                self.assertFalse(search.thumbnails.cache)
                self.assertFalse(search.results)

        def test_note_batch_selection_pagination_and_retry_failed_only(self):
            from email.message import Message
            from io import BytesIO
            import time
            self.win.resize(880, 620)
            self.ctrl.account_store.save_session(dict(token="local", expirationDate=time.time() + 1000))
            self.ctrl._sync_account_state()
            note = dict(recordId="123", rawTitle="旅行行程", rawText="海边旅行计划")
            def record(n):
                return dict(note=note, dataTypeExtra=dict(attachmentId=n, fileName="行程.pdf",
                            attachmentTypeStr="TYPE_FILE_CARD", fileSize=4, createTime=1782912000000, url=str(n)))
            def wait_for_idle(obj):
                for _ in range(100):
                    QTest.qWait(20)
                    if not obj.busy:
                        return
                self.fail("Note request did not finish")
            calls = []
            def fetch(request, timeout):
                n = request.full_url.split("?")[0].split("/")[-1]
                calls.append(n)
                if n == "2" and calls.count(n) == 1:
                    raise OSError()
                response = BytesIO(n.encode() * 4)
                response.status = 200
                response.headers = Message()
                response.headers["Content-Length"] = "4"
                return response
            search = self.ctrl.noteSearch
            pages = [([], False), ([record(1), record(1)], True), ([record(1), record(2)], False)]
            with patch("notes_search.search_page", side_effect=pages), patch("note_downloads.build_opener") as opener:
                opener.return_value.open.side_effect = fetch
                self.click("openSearch")
                self.item("sideQuery").setProperty("text", "旅行")
                self.click("side-notes")
                wait_for_idle(search)
                self.click("noteAttachments")
                wait_for_idle(search)
                self.assertEqual(len(search.results), 1)
                self.click("selectAllNotes")
                self.assertTrue(self.item("selectNote-0").property("checked"))
                self.click("noteMore")
                wait_for_idle(search)
                self.assertEqual(len(search.results), 2)
                self.assertTrue(self.item("selectNote-1").property("checked"))
                self.click("selectNote-0")
                self.assertFalse(self.item("selectNote-0").property("checked"))
                QTest.keyClick(self.win, Qt.Key_A, Qt.ControlModifier)
                QTest.qWait(40)
                self.assertTrue(self.item("selectNote-0").property("checked"))
                self.click("saveSelectedNotes")
                wait_for_idle(search.downloads)
                self.assertTrue(search.downloads.canRetry, search.downloads.hint)
                self.assertEqual(calls, ["1", "2"])
                self.screenshot("note-partial")
                self.click("retryNoteDownload")
                wait_for_idle(search.downloads)
                self.assertEqual(calls, ["1", "2", "2"])
                self.assertFalse(search.downloads.canRetry)
                self.assertEqual((self.paths.downloads / "行程.pdf").read_bytes(), b"1111")
                self.assertEqual((self.paths.downloads / "行程 (1).pdf").read_bytes(), b"2222")
                self.screenshot("note-complete")
                self.click("dismissNoteDownload")
                self.assertFalse(search.downloads.hint)

        def test_search_history_discards_drafts_and_confirms_before_persisting(self):
            self.win.resize(880, 620)
            history = self.ctrl.searchHistory
            self.click("openSearch")
            self.item("sideQuery").setProperty("text", "未提交的内容")
            self.escape()
            self.assertFalse(history.recent)
            history.record("本地项目")
            history.record("待删除")
            self.click("openSearch")
            self.click("forget-0")
            self.assertEqual(history.recent, ["本地项目"])
            self.screenshot("search-history")
            self.item("historyMode").forceActiveFocus()
            QTest.keyClick(self.win, Qt.Key_Down)
            QTest.qWait(165)
            self.assertEqual(history.mode, 0)
            self.click("confirmAction", wait=175)
            self.assertEqual(history.mode, 1)
            path = self.paths.config / "search-history-local.json"
            self.assertEqual(json.loads(path.read_text())["terms"], ["本地项目"])
            self.ctrl.account_store.save_session({"token": "fake", "user": {"ssoId": "new"}})
            self.ctrl._sync_account_state()
            QTest.qWait(170)
            self.assertFalse(history.recent)
            self.assertEqual(history.mode, 0)
            self.click("openSearch")
            self.assertEqual(self.item("sideQuery").property("text"), "")

        def test_search_phone_source_filter_clears_selection_and_preserves_download_target(self):
            self.win.resize(880, 620)
            self.device()
            self.click("openSearch")
            self.item("sideQuery").setProperty("text", "记录")
            QTest.keyClick(self.win, Qt.Key_Return)
            QTest.qWait(90)
            self.ctrl.update(self.ctrl.fileActionsChanged, searchWord="记录")
            rows = [dict(name="记录.txt", path="/记录.txt", searchSource=1, size=80, is_dir=False),
                    dict(name="记录.jpg", path="/记录.jpg", searchSource=2, size=108, is_dir=False)]
            self.ctrl.describe_files(rows)
            self.ctrl.update(self.ctrl.filesChanged, files=rows, loading=False)
            QTest.qWait(90)
            self.click("entry-0")
            self.assertTrue(self.item("download").isEnabled())
            self.item("searchOrigin").forceActiveFocus()
            QTest.keyClick(self.win, Qt.Key_Down)
            QTest.keyClick(self.win, Qt.Key_Down)
            QTest.qWait(110)
            self.assertEqual(self.item("fileGrid").property("count"), 1)
            self.assertFalse(any(i.objectName() == "download" for i in self.items(self.win.contentItem())))
            self.screenshot("search-source")
            self.click("entry-1")
            self.click("download")
            self.command.assert_called_with(file_command("get", [rows[1]["path"]]))
            self.click("resetFilters")
            self.assertEqual(self.item("fileGrid").property("count"), 2)

        def test_search_local_actions_recheck_selection_and_preserve_existing_files(self):
            self.win.resize(880, 620)
            folder = self.paths.downloads
            folder.mkdir()
            original = folder / "旅行计划.PDF"
            original.write_bytes(b"sample")
            occupied = folder / "已存在.txt"
            occupied.write_text("保留")
            self.ctrl.search.choose(QUrl.fromLocalFile(str(folder)))
            self.click("openSearch")
            self.item("sideQuery").setProperty("text", "旅行")
            self.click("side-local")
            self.wait_search()
            self.click("localMore-0")
            self.click("menu-details", wait=170)
            self.assertIn("6 B", self.item("localInfo").property("text"))
            self.screenshot("local-details")
            self.click("localApply", wait=180)
            self.click("localMore-0")
            with patch.object(self.ctrl.desktopFiles, "copy_local", return_value=True) as export:
                self.click("menu-copy")
                export.assert_called_once_with(original)
            self.click("localMore-0")
            self.click("menu-rename", wait=160)
            self.item("localRename").setProperty("text", occupied.name)
            self.click("localApply")
            self.assertIn("同名", self.item("localError").property("text"))
            self.assertEqual(occupied.read_text(), "保留")
            self.screenshot("local-conflict")
            self.item("localRename").setProperty("text", "旅行安排.pdf")
            self.click("localApply", wait=180)
            self.wait_search()
            renamed = folder / "旅行安排.pdf"
            self.assertEqual(renamed.read_bytes(), b"sample")
            self.assertFalse(original.exists())
            self.assertEqual(self.ctrl.search.results[0]["name"], renamed.name)
            self.click("localMore-0")
            self.click("menu-trash", wait=180)
            self.assertTrue(renamed.exists())
            renamed.write_text("有修改")
            self.click("localApply")
            self.assertIn("已改变", self.item("localError").property("text"))
            self.assertEqual(renamed.read_text(), "有修改")
            self.escape()

        def test_search_offline_folder_and_ordered_phone_answer(self):
            self.win.resize(880, 620)
            folder = self.paths.downloads
            folder.mkdir()
            (folder / "旅行计划.PDF").write_bytes(b"sample")
            (folder / "link.pdf").symlink_to(folder / "旅行计划.PDF")
            (folder / ".secret.pdf").touch()
            self.ctrl.search.choose(QUrl.fromLocalFile(str(folder)))
            self.click("openSearch")
            self.item("sideQuery").setProperty("text", "pdf")
            self.click("side-local")
            self.wait_search()
            self.assertEqual(self.item("extendedResults").property("count"), 1)
            self.assertEqual(self.ctrl.search.results[0]["name"], "旅行计划.PDF")
            self.screenshot("search-local")
            self.item("searchKind").forceActiveFocus()
            QTest.keyClick(self.win, Qt.Key_Down)
            self.wait_search()
            self.assertEqual(self.item("extendedResults").property("count"), 0)
            QTest.keyClick(self.win, Qt.Key_Down)
            self.wait_search()
            self.assertEqual(self.item("extendedResults").property("count"), 1)
            self.click("resetFilters")
            self.device()
            self.item("query").setProperty("text", "上次旅行的照片")
            with patch.object(self.ctrl, "active_file_device", return_value="phone"), \
                    patch.object(self.ctrl, "write_file_request", return_value=True) as wire:
                self.click("searchAI")
            req = wire.call_args.args[0]
            for pos, text in [(1, "附近。"), (0, "海滩")]:
                self.ctrl.search.handle(dict(api="push.ai.search", deviceId="phone",
                    result=dict(queryId=req["body"]["queryId"], flag=3, pos=pos, result=text, isCompleted=pos == 1)))
            QTest.qWait(50)
            self.assertEqual(self.item("phoneAnswer").property("text"), "海滩附近。")
            self.assertFalse(self.ctrl.search.busy)
            self.screenshot("search-ai")
            self.ctrl._clear_files()
            self.assertFalse(self.ctrl.search.answer)

        def test_destination_picker_confirms_copy_and_preserves_the_original_directory(self):
            self.device()
            self.click("card-files")
            self.click("category-0")
            c = self.ctrl
            c._active_device, c._selection = "112233445566", 88
            state = dict(connected=True, selection=88, device_id=c._active_device, multi_device=True,
                         file_ready=False, management_ready=True)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            c.update(c.connectionChanged, multiDevice=True, managementReady=True, fileReady=False)
            root = "/storage/emulated/0"
            c.update(c.filesChanged, files=[dict(name="报告.pdf", path=root+"/报告.pdf", is_dir=False,
                     typeLabel="PDF", modified="", bucket="", sizeLabel="")])
            QTest.qWait(100)
            with patch.object(c, "write_file_request", return_value=True) as write:
                def answer(path, children):
                    req = write.call_args.args[0]
                    self.assertEqual(req["api"], "file.select.path")
                    self.assertEqual(req["body"]["filePath"], path)
                    rows = [dict(fileType="files",filePath=path+"/"+name) for name in children]
                    c.phoneFolders.handle(req["sessionId"], req | dict(result=dict(data=dict(
                        result=rows, pageNo=1, total=len(rows), currentPath=path))))
                    QTest.qWait(110)
                self.click("entry-0", button=Qt.RightButton)
                self.click("menu-copyTo", wait=200)
                self.assertFalse(self.item("useFolder").isEnabled())
                answer(root, ["DCIM","Download","Documents","Pictures","Music"])
                self.screenshot("file-destination")
                self.click("destination-2")
                answer(root+"/Documents", [])
                self.assertTrue(self.item("useFolder").isEnabled())
                self.assertEqual(self.item("folderPath").property("text"), root+"/Documents")
                self.click("folderUp")
                answer(root, ["DCIM", "Documents"])
                self.click("destination-1")
                answer(root+"/Documents", [])
                self.click("keepBoth")
                self.assertFalse(c.fileBusy)
                self.click("useFolder")
                self.assertTrue(c.fileBusy)
                req = write.call_args.args[0]
                self.assertEqual((req["api"], req["body"]["targetFileInfo"]["data"], req["body"]["conflictPolicy"]),
                                 ("file.operate", root+"/Documents", 1))
                self.assertEqual((c.remotePath, c.files[0]["name"]), (root,"报告.pdf"))

        def test_file_observer_defers_changes_while_selected_and_stops_with_page(self):
            from PySide6.QtNetwork import QLocalSocket
            self.device()
            c = self.ctrl
            c._active_device, c._selection = "112233445566", 8
            c.update(c.connectionChanged, multiDevice=True, managementReady=True)
            self.click("card-files")
            c.update(c.filesChanged, files=[dict(name="例子.txt", path="/storage/emulated/0/例子.txt",
                is_dir=False, typeLabel="TXT", modified="", bucket="", sizeLabel="")])
            QTest.qWait(90)
            api = {"file_watch_api": 1}
            watch = c.fileWatch
            with patch.object(c.oshare, "state", return_value=QLocalSocket.ConnectedState), \
                    patch.object(c, "request_files", return_value=True) as refresh:
                watch.tick(api)
                self.assertTrue(self.command.call_args.args[0].endswith(" on"))
                self.click("entry-0")
                watch.handle(dict(api="file.recently.list", deviceId=c._active_device, selection=8,
                                  changedFolders=["/storage/emulated/0"]))
                self.assertTrue(watch.dirty)
                watch._quiet = 0
                watch.tick(api)
                refresh.assert_not_called()
                self.click("clearSelection")
                watch._next = 0
                watch.tick(api)
                refresh.assert_called_once_with(1)
                self.click("nav-mirror")
                self.assertTrue(self.command.call_args.args[0].endswith(" off"))

        def test_file_dynamic_sources_counts_and_detail_follow_phone(self):
            self.device()
            c = self.ctrl
            c._active_device, c._selection = "112233445566", 88
            state = dict(connected=True, multi_device=True, device_id=c._active_device,
                         selection=88, management_ready=True)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            c.update(c.connectionChanged, multiDevice=True, managementReady=True, fileReady=False)
            self.click("card-files")
            meta = c.fileMetadata
            with patch.object(c, "write_file_request", return_value=True) as write:
                meta.tick()
                req = write.call_args.args[0]
                self.assertEqual(req["api"], "file.root")
                meta.handle(req["sessionId"], req | {"result": {"data": [
                    dict(id=2049), dict(id=1, count=0), dict(id=2, count=2332), dict(id=1001, count=1),
                    dict(id=512, pkgName="org.example.unknown", name="随身文件测试应用", count=99),
                    dict(id=512, pkgName="com.tencent.mm", name="微信", count=7)]}})
                QTest.qWait(100)
                self.assertEqual(self.item("categoryCount-1").property("text"), "0")
                self.assertEqual(self.item("categoryCount-2").property("text"), "999+")
                self.click("category--2")
                self.assertEqual(self.item("category-10000").property("text"), "随身文件测试应用")
                self.click("category-10000")
                c.update(c.filesChanged, files=[dict(name="目录", path="/storage/emulated/0/目录", is_dir=True,
                         typeLabel="文件夹", modified="", bucket="", sizeLabel="")])
                QTest.qWait(80)
                self.click("entry-0", button=Qt.RightButton)
                self.click("menu-details", wait=200)
                req = write.call_args.args[0]
                self.assertEqual(req["api"], "file.info.search")
                meta.handle(req["sessionId"], req | {"result": {"result": json.dumps([
                    dict(filePath=c.files[0]["path"], fileType="files", fileSize=4096,
                         folderItem=27, lastModifyDate="2026/10/25 18:40:00")])}})
                QTest.qWait(100)
                self.assertIn("包含 27 项", self.item("phoneFileFacts").property("text"))
                self.assertIn("已核对", self.item("phoneFileStatus").property("text"))
                self.screenshot("phone-detail")
                self.escape()
                self.assertFalse(meta.detail)
                self.screenshot("phone-categories")

        def test_file_list_headers_and_layout_are_specific_to_the_current_tab(self):
            self.device()
            c = self.ctrl
            c._active_device = "aa"
            self.click("card-files")
            self.click("category-0")
            self.click("switchView")
            self.assertFalse(c.fileGrid)
            self.click("heading-7")
            self.assertEqual((c.fileSort,c.fileReverse),(7,False))
            self.click("heading-7")
            self.assertTrue(c.fileReverse)
            self.click("category-2048")
            self.assertTrue(c.fileGrid)
            self.assertEqual((c.fileSort,c.fileReverse),(9,False))
            self.click("category-0")
            self.assertFalse(c.fileGrid)
            self.assertEqual((c.fileSort,c.fileReverse),(7,True))
            c.update(c.filesChanged, files=[dict(name="收据 2.pdf",path="/storage/emulated/0/收据 2.pdf",
                     bucket="",is_dir=False,sizeLabel="1.2 MB",modified="2027/01/01 12:31",typeLabel="PDF")],
                     filePages=3,pageNumber=1,hasNextPage=True,fileHint="本页 1 项")
            self.click("showFileSort",wait=120)
            self.screenshot("file-sort")
            self.assertLess(self.center("heading-7").y(), 170)
            self.assertLess(self.center("entry-0").y() - self.center("heading-7").y(), 90)
            self.click("menu-0")
            self.assertEqual((c.fileSort,c.fileReverse),(0,False))

        def test_phone_paste_in_empty_folder_review_shortcuts_and_menu(self):
            from PySide6.QtCore import QMimeData, QObject, Signal

            class Clipboard(QObject):
                dataChanged = Signal()
                data = QMimeData()

                def mimeData(self):
                    return self.data

            self.device()
            self.click("card-files")
            self.click("category-0")
            c = self.ctrl
            c._active_device, c._ready_peers, c._selection, c._tracked = "aa", {"aa"}, 5, True
            destination = "/storage/emulated/0/Documents"
            state = dict(connected=True, device_id="AA", selection=5, multi_device=True,
                         file_ready=True, transfer_api=1, paste_guard_api=1)
            (self.paths.runtime / "oplus-connectd-state.json").write_text(json.dumps(state))
            c.update(c.connectionChanged, multiDevice=True, managementReady=True)
            c.update(c.filesChanged, files=[], remotePath=destination)
            self.paths.downloads.mkdir(exist_ok=True)
            file = self.paths.downloads / "出行计划 #1.pdf"
            file.write_bytes(b"1234")
            folder = self.paths.downloads / "湖边照片"
            folder.mkdir()
            clipboard = Clipboard()
            clipboard.data.setUrls([QUrl.fromLocalFile(str(p)) for p in (file, folder)])
            read = self.enterContext(patch("phone_paste.QGuiApplication.clipboard", return_value=clipboard))
            QTest.qWait(80)
            self.click("fileGrid")
            read.assert_not_called()
            QTest.keyClick(self.win, Qt.Key_V, Qt.ControlModifier)
            QTest.qWait(180)
            self.assertEqual(self.item("pasteDestination").property("text"), destination)
            self.screenshot("phone-paste")
            clipboard.dataChanged.emit()
            QTest.qWait(80)
            self.assertFalse(c.phonePaste.active)
            self.click("import")
            self.click("menu-pasteLocal", wait=180)
            self.assertTrue(c.phonePaste.active)
            self.escape()
            self.assertFalse(c.phonePaste.active)
            self.assertFalse(c.transfer_queue.jobs)
            c.update(c.fileActionsChanged, clipboardLabel="复制 1 项")
            self.click("fileGrid")
            QTest.keyClick(self.win, Qt.Key_V, Qt.ControlModifier | Qt.ShiftModifier)
            QTest.qWait(180)
            self.click("sendPhonePaste")
            self.assertFalse(c.phonePaste.active)
            self.assertEqual([job["path"] for job in reversed(c.transfer_queue.jobs)], [str(file), str(folder)])
            self.assertEqual(c.clipboardLabel, "复制 1 项")
            self.assertEqual(json.loads(self.command.call_args.args[0][9:])["target"], destination)

        def test_file_categories_selection_menus_and_search(self):
            self.win.resize(880, 620)
            self.device()
            self.click("card-files")
            self.assertEqual(self.ctrl.fileCategory, 2048)
            self.click("category-0")
            self.assertEqual(self.ctrl.fileCategory, 0)
            self.assertTrue(self.item("category-1001").isEnabled())
            paths = ["/Documents", "/a b.txt", "/c.pdf"]
            self.ctrl.update(self.ctrl.filesChanged, files=[
                dict(name=Path(p).name, path=p, is_dir=i == 0, typeLabel=Path(p).suffix[1:] or "文件夹",
                     modified="", bucket="", sizeLabel="") for i, p in enumerate(paths)])
            QTest.qWait(80)
            self.click("entry-1")
            self.click("entry-2", Qt.ControlModifier)
            self.screenshot("files")
            self.click("download")
            self.command.assert_called_once_with(file_command("get", paths[1:]))
            self.click("clearSelection")
            self.click("switchView")
            self.click("entry-2", button=Qt.RightButton)
            self.assertTrue(self.item("menu-delete").isEnabled())
            self.click("menu-download")
            self.command.assert_called_with(file_command("get", paths[2:]))
            self.click("openSearch")
            self.assertTrue(self.item("sideQuery").hasActiveFocus())
            for key in (Qt.Key_P, Qt.Key_D, Qt.Key_F):
                QTest.keyClick(self.win, key)
            QTest.qWait(80)
            self.assertEqual(self.item("fileGrid").property("count"), 1)
            QTest.keyClick(self.win, Qt.Key_Return)
            QTest.qWait(80)
            self.assertTrue(self.item("query").hasActiveFocus())
            self.escape()
            self.assertEqual(self.win.property("section"), "files")
            self.assertEqual(self.item("fileGrid").property("count"), 3)
            self.click("openSearch")
            self.assertEqual(self.item("recent-0").property("text"), "pdf")
            self.click("clearRecent", wait=180)
            self.click("confirmAction")
            self.assertFalse(any(i.objectName() == "recent-0" for i in self.items(self.win.contentItem())))
            self.escape()
            self.click("entry-1")
            QTest.keyClick(self.win, Qt.Key_L, Qt.ControlModifier)
            QTest.qWait(80)
            self.assertTrue(self.item("pathField").hasActiveFocus())
            self.item("pathField").setProperty("text", "/storage/emulated/0/DCIM/Camera")
            QTest.keyClick(self.win, Qt.Key_Return)
            QTest.qWait(80)
            self.assertEqual(self.ctrl.remotePath, "/storage/emulated/0/DCIM/Camera")
            self.click("crumb-1")
            self.assertEqual(self.ctrl.remotePath, "/storage/emulated/0/DCIM")
            self.click("category--2")
            self.assertTrue(self.item("category-2050").isEnabled())

    unittest.main(argv=[sys.argv[0], "DesktopScenarios"], verbosity=2)
elif __name__ == "__main__":
    unittest.main()

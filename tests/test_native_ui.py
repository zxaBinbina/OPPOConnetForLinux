"""Drive the actual desktop QML offscreen, using temporary settings and synthetic devices."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class NativeUiTests(unittest.TestCase):
    def test_offscreen_interactions(self):
        # Other controller tests create a QCoreApplication. Qt requires a fresh
        # process for QApplication and the software scene graph.
        result = subprocess.run([sys.executable, __file__, "--qt"], cwd=ROOT,
                                capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__" and "--qt" in sys.argv:
    os.environ.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software", QT_SCALE_FACTOR="1")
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

        def escape(self):
            QTest.keyClick(self.win, Qt.Key_Escape)
            QTest.qWait(60)

        def device(self, connected=True):
            self.ctrl.update(self.ctrl.connectionChanged, running=True, hasPaired=True,
                             connected=connected, deviceName="测试设备", fileReady=connected,
                             devices=[{"name": "测试设备", "connected": connected}])
            QTest.qWait(280)

        def test_welcome_pairing_login_and_disabled_hint(self):
            self.assertEqual((self.win.width(), self.win.height()), (960, 688))
            assistant = self.item("nav-assistant")
            self.assertFalse(assistant.isEnabled())
            QTest.mouseMove(self.win, self.center("nav-assistant"))
            QTest.qWait(650)
            self.assertIn(assistant.property("reason"), [i.property("text") for i in self.items(self.win.contentItem())])
            self.click("nav-assistant")
            self.assertEqual(self.win.property("section"), "devices")
            self.click("welcomeManual", wait=200)
            self.assertFalse(self.item("usbTab").isEnabled())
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

        def test_preferences_and_content_sync(self):
            self.click("settings", wait=200)
            self.assertFalse(self.item("settings-assistant").isEnabled())
            color = self.win.color()
            self.click("appearance")
            self.click("menu-2")
            self.assertNotEqual(color, self.win.color())
            self.click("settings-connect")
            initial = self.ctrl.clipboardOn
            self.click("clipboardSwitch")
            config = json.loads((self.paths.config / "config.json").read_text())
            self.assertEqual(config["castScreenSettingMap"]["linux"]["peerClipboardOn"], not initial)
            self.escape()
            self.assertEqual(self.win.property("section"), "devices")
            self.device()
            self.click("card-sync", wait=200)
            self.assertFalse(self.item("sync-new").isEnabled())
            self.click("syncSettings", wait=200)
            self.assertTrue(self.item("clipboardSwitch").isEnabled())
            self.escape()
            self.click("card-sync", wait=200)
            self.click("sync-notifications")
            self.assertEqual(self.win.property("section"), "notifications")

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
                self.click("miniFiles")
            finally:
                self.win = main
            self.assertTrue(main.isVisible())
            self.assertEqual(main.property("section"), "files")

        def test_file_categories_selection_menus_and_search(self):
            self.device()
            self.click("card-files")
            self.assertEqual(self.ctrl.fileCategory, 2048)
            self.click("category-0")
            self.assertEqual(self.ctrl.fileCategory, 0)
            self.assertFalse(self.item("category-1001").isEnabled())
            paths = ["/Documents", "/a b.txt", "/c.pdf"]
            self.ctrl.update(self.ctrl.filesChanged, files=[
                dict(name=Path(p).name, path=p, is_dir=i == 0, typeLabel=Path(p).suffix[1:] or "文件夹",
                     modified="", bucket="", sizeLabel="") for i, p in enumerate(paths)])
            QTest.qWait(80)
            self.click("entry-1")
            self.click("entry-2", Qt.ControlModifier)
            self.click("download")
            self.command.assert_called_once_with(file_command("get", paths[1:]))
            self.click("clearSelection")
            self.click("switchView")
            self.click("entry-2", button=Qt.RightButton)
            self.assertFalse(self.item("menu-delete").isEnabled())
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
            self.assertFalse(self.item("category-2050").isEnabled())

    unittest.main(argv=[sys.argv[0], "DesktopScenarios"], verbosity=2)
elif __name__ == "__main__":
    unittest.main()

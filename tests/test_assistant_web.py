"""The official chat bridge is exercised without loading a live page."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QObject, Signal
from assistant_web import AssistantWeb, CHAT, chat_url, external_url
from oppo_account import AccountSessionStore


class Ui(QObject):
    toast = Signal(str)

    def __init__(self, root):
        super().__init__()
        self.account_store = AccountSessionStore(root)
        self.openAccountLogin = MagicMock()
        self.notesBridge = MagicMock(busy=False)
        self.session = dict(token="mock-令牌", expirationDate=time.time() + 600, user=dict(ssoId="a"))


class Web(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ui = Ui(self.root)
        self.chat = AssistantWeb(self.ui)

    def test_uses_exact_chat_origin_and_only_opens_approved_links(self):
        self.assertTrue(chat_url(CHAT))
        for url in ("file:///tmp/test", "javascript:void(0)", "http://xiaobu.coloros.com/chat",
                    "https://other@xiaobu.coloros.com/chat", "https://xiaobu.coloros.com.evil.invalid/chat",
                    "https://xiaobu.coloros.com:8443/chat", "https://xiaobu.coloros.com/%2fchat",
                    "https://xiaobu.coloros.com/upload"):
            self.assertFalse(chat_url(url))
        for url in ("data:text/plain,test", "https://u:p@example.org/", "http://example.org/",
                    "https://example.org/\n", "https://example.org:1234", "https://" + "a" * 4096):
            self.assertIsNone(external_url(url))
        self.assertFalse(self.chat.accepts(CHAT))
        self.ui.account_store.save_session(self.ui.session)
        self.chat.start()
        links = []
        self.chat.linkRequested.connect(links.append)
        with patch("assistant_web.QDesktopServices.openUrl") as opened:
            self.chat.bridge.preview("file:///tmp")
            self.chat.preview("https://example.org/test")
            self.chat.preview("https://other.example.org/")
            self.assertEqual(links, ["https://example.org/test"])
            opened.assert_not_called()
            self.chat.confirmExternal(True)
            self.assertEqual(opened.call_args.args[0].toString(), links[0])
            self.chat.confirmExternal(True)
            self.chat.preview(links[0])
            self.chat.close()
            self.chat.confirmExternal(True)
            opened.assert_called_once()

    def test_identity_change_clears_in_memory_script_and_cannot_refresh_another_account(self):
        self.chat.start()
        self.ui.openAccountLogin.assert_called_once()
        self.assertFalse(self.chat.active)
        self.ui.account_store.save_session(self.ui.session)
        self.chat.start()
        self.assertTrue(self.chat.accepts(CHAT))
        self.assertIn("electronAPI", self.chat.script(True, 123))
        self.assertFalse(hasattr(self.chat.bridge, "script"))
        self.assertEqual([p.name for p in self.root.iterdir()], ["account_session.json"])
        refreshed = []
        self.chat.refresh.connect(lambda: refreshed.append(True))
        new = self.ui.session | dict(token="renewed")
        self.ui.account_store.save_session(new)
        self.chat.check_account(new)
        self.assertIn("renewed", self.chat.script(False, 60))
        self.assertEqual(refreshed, [True])
        other = new | dict(token="unrelated", user=dict(ssoId="b"))
        self.ui.account_store.save_session(other)
        self.assertFalse(self.chat.script(True, 100))
        self.chat.bridge.invalid()
        self.ui.notesBridge.handleInvalidToken.assert_not_called()
        self.assertFalse(self.chat.active)
        self.chat.start()
        self.chat.check_account(None)
        self.assertFalse(self.chat.active)

    def test_temporary_webengine_runs_api_only_in_trusted_top_frame(self):
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
                   QTWEBENGINE_CHROMIUM_FLAGS='--disable-gpu --disable-background-networking --host-resolver-rules="MAP * ~NOTFOUND"',
                   XDG_CONFIG_HOME=str(self.root / "config"), XDG_CACHE_HOME=str(self.root / "cache"),
                   XDG_DATA_HOME=str(self.root / "data"), PULSE_SERVER="unix:/dev/null")
        result = subprocess.run([sys.executable, str(Path(__file__)), "--web", str(self.root)],
                                cwd=ROOT, capture_output=True, text=True, timeout=35, env=env)
        self.assertEqual(result.returncode, 0, result.stderr[-1400:])


def web_check(folder):
    from PySide6.QtCore import QUrl
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineScript, QWebEngineUrlRequestInterceptor
    from PySide6.QtWebChannel import QWebChannel
    from PySide6.QtWebEngineQuick import QtWebEngineQuick
    from PySide6.QtQml import QQmlComponent, QQmlApplicationEngine
    from PySide6.QtCore import Property
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest

    class Offline(QWebEngineUrlRequestInterceptor):
        def interceptRequest(self, request):
            if request.requestUrl().scheme() not in ("about", "data"):
                request.block(True)

    QtWebEngineQuick.initialize()
    app = QApplication([])
    ui = Ui(folder)
    ui.account_store.save_session(ui.session)
    host = AssistantWeb(ui)
    host.start()
    profile = QWebEngineProfile(app)
    offline = Offline()
    profile.setUrlRequestInterceptor(offline)
    assert profile.isOffTheRecord()
    page = QWebEnginePage(profile, app)
    channel = QWebChannel(page)
    channel.registerObject("xiaobuHost", host.bridge)
    page.setWebChannel(channel)
    script = QWebEngineScript()
    script.setSourceCode(host.script(True, 180))
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    script.setRunsOnSubFrames(False)
    page.scripts().insert(script)

    def wait(condition):
        for _ in range(250):
            if condition():
                return
            QTest.qWait(15)
        raise AssertionError("Offline chat page timed out")

    def check(source):
        values = []
        page.runJavaScript(source, lambda result: values.append(result))
        wait(lambda: values)
        assert values[0] is True, source[:80]

    loaded = []
    page.loadFinished.connect(loaded.append)
    page.setHtml("<!doctype html><iframe srcdoc='hello'></iframe>", QUrl(CHAT))
    wait(lambda: loaded)
    check("window.electronAPI && electronAPI.getThemeMode()==='dark' && electronAPI.getToken()==='mock-令牌'")
    check("typeof frames[0].electronAPI === 'undefined'")
    check("electronAPI.setStoreValue('n', 42); electronAPI.getStoreValue('n')===42")
    check("electronAPI.openExternalLink('https://example.org/'); true")
    wait(lambda: host._pending_url)
    host.appearance(False, 65)
    QTest.qWait(60)
    check("electronAPI.getThemeMode()==='light'")
    loaded.clear()
    page.setHtml("<!doctype html><p>untrusted</p>", QUrl("https://example.invalid/chat"))
    wait(lambda: loaded)
    check("typeof window.electronAPI === 'undefined'")
    page.deleteLater()
    QTest.qWait(40)

    # Exercise the actual QML view with a synthetic document instead of a GET.
    class Backend(QObject):
        assistantWeb = Property(QObject, lambda self: host, constant=True)

    host.confirmExternal(False)
    backend = Backend()
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("backend", backend)
    engine.rootContext().setContextProperty("appFont", "Sans")
    engine.rootContext().setContextProperty("officialAssets", QUrl.fromLocalFile(str(ROOT / "ui/assets") + "/").toString())
    view = ROOT / "ui/AssistantChat.qml"
    component = QQmlComponent(engine)
    markup = '''<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'">
        <script>document.title=window.electronAPI && electronAPI.getToken()==='mock-令牌'?'ready':'missing';</script>'''
    import json
    text = view.read_text()
    assert text.count("else chat.url = host.url") == 1
    text = text.replace("else chat.url = host.url", f"else chat.loadHtml({json.dumps(markup)}, host.url)")
    # loadHtml uses data:text for the initial navigation even with an HTTPS
    # base URL. Only the test component may load our inline fixture.
    text = text.replace("if (request.isMainFrame &&", 'if (request.isMainFrame && !request.url.toString().startsWith("data:text/html") &&')
    component.setData(text.encode(), QUrl.fromLocalFile(str(view)))
    assert component.isReady(), component.errorString()
    root = component.create()
    web = root.findChild(QObject, "assistantWebView")
    wait(lambda: web.property("title") in ("ready", "missing"))
    assert web.property("title") == "ready"
    root.deleteLater()
    QTest.qWait(50)


if __name__ == "__main__" and "--web" in sys.argv:
    web_check(Path(sys.argv[-1]))

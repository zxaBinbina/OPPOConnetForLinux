#!/usr/bin/env python3
"""On-demand standalone QtWebEngine window for OPPO Cloud Notes & Heytap login.

Keeping QtWebEngine in an on-demand subprocess ensures the main OPPO Connect client
stays lightweight when Cloud Notes is not open; closing this window releases all
Chromium memory immediately.
"""
from __future__ import annotations

from pathlib import Path
import argparse
import fcntl
import json
import os
import signal
import socket
import sys

from PySide6.QtCore import QFile, QIODevice, QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtNetwork import QLocalServer
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineScript
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_backend import NativePaths, PROJECT_ROOT
from oppo_account import (
    AccountSessionStore,
    DOMESTIC_NOTES_URL,
    build_login_host_html,
    exchange_code,
    logout_token,
    parse_logon_callback,
    renew_token,
)


def build_bridge_script(initial_token: str, initial_store: dict) -> str:
    """Build DocumentCreation script exposing official `window.electronAPI` and `window.jsFun`."""
    qwebchannel_js = ""
    qfile = QFile(":/qtwebchannel/qwebchannel.js")
    if qfile.open(QIODevice.OpenModeFlag.ReadOnly):
        qwebchannel_js = bytes(qfile.readAll()).decode("utf-8", errors="replace")
        qfile.close()
    token_json = json.dumps(initial_token, ensure_ascii=False)
    store_json = json.dumps(initial_store, ensure_ascii=False)
    return f"""
{qwebchannel_js}
(function() {{
  if (window.top !== window) return;
  const notesOrigin = location.origin === 'https://owork-api-cn.oppo.com';
  let _token = {token_json};
  const _store = {store_json};
  const _langCallbacks = [];
  const _themeCallbacks = [];
  const _searchCallbacks = [];
  let _searchReady = false;
  function deliverSearch() {{
    if (!_searchReady || !_searchCallbacks.length || !notesOrigin) return;
    _searchReady = false;
    _bridgeReady.then(b => {{
      if (b && b.takeSearchResult) b.takeSearchResult(raw => {{
        if (raw) _searchCallbacks.forEach(cb => cb(JSON.parse(raw)));
      }});
    }});
  }}
  let _bridge = null;
  let _bridgeReadyResolve = null;
  const _bridgeReady = new Promise(resolve => {{ _bridgeReadyResolve = resolve; }});

  function connectBridge() {{
    if (typeof QWebChannel === 'function' && window.qt && window.qt.webChannelTransport) {{
      new QWebChannel(window.qt.webChannelTransport, function(channel) {{
        _bridge = channel.objects.oppoBridge;
        if (_bridge && _bridge.tokenUpdated) {{
          _bridge.tokenUpdated.connect(function(tok) {{ _token = tok || ''; }});
        }}
        _bridgeReadyResolve(_bridge);
      }});
    }} else {{
      _bridgeReadyResolve(null);
    }}
  }}
  connectBridge();

  window.__oppoUpdateToken = function(tok) {{
    _token = tok || '';
  }};

  window.jsFun = {{
    doAction: function(state, data, countryCode) {{
      _bridgeReady.then(b => b && b.loginAction(Number(state) || 0, String(data == null ? '' : data), String(countryCode || 'CN')));
    }}
  }};

  if (!notesOrigin) return;
  window.electronAPI = {{
    toLogin: async function() {{
      const b = await _bridgeReady;
      if (b) {{
        const tok = await new Promise(resolve => b.requestToken(resolve));
        _token = tok || _token;
      }}
      return _token;
    }},
    getToken: function() {{
      return _token;
    }},
    getLang: function() {{
      return 'zh-CN';
    }},
    getThemeMode: function() {{
      return 'light';
    }},
    invalidToken: async function() {{
      const b = await _bridgeReady;
      if (b) {{
        const tok = await new Promise(resolve => b.handleInvalidToken(resolve));
        _token = tok || '';
      }}
      return _token;
    }},
    picPreview: function(url) {{
      _bridgeReady.then(b => b && b.openExternal(String(url || '')));
    }},
    showMasked: function(_flag) {{}},
    openExternalLink: function(url) {{
      _bridgeReady.then(b => b && b.openExternal(String(url || '')));
    }},
    onChangeLang: function(cb) {{
      if (typeof cb === 'function') _langCallbacks.push(cb);
    }},
    onChangeTheme: function(cb) {{
      if (typeof cb === 'function') _themeCallbacks.push(cb);
    }},
    getSidebarWidth: async function() {{
      return 0;
    }},
    setStoreValue: function(key, value) {{
      _store[String(key)] = value;
      _bridgeReady.then(b => b && b.setStoreValue(String(key), JSON.stringify(value)));
    }},
    getStoreValue: function(key) {{
      return _store[String(key)];
    }},
    logger: {{
      debug: function() {{}},
      info: function() {{}},
      error: function(tag, msg) {{
        console.error('[note]', tag, msg);
      }}
    }},
    startListenSearchData: function() {{ _searchReady = true; deliverSearch(); }},
    openSearchResult: function(cb) {{
      if (typeof cb === 'function') _searchCallbacks.push(cb);
      deliverSearch();
    }}
  }};
}})();
"""


class NotesBridge(QObject):
    tokenUpdated = Signal(str)
    loginRequested = Signal()
    authCodeReceived = Signal(str, str)
    statusMessage = Signal(str)

    def __init__(self, store: AccountSessionStore, parent=None):
        super().__init__(parent)
        self.store = store
        self.kv = store.load_notes_store()

    def current_token(self) -> str:
        session = self.store.load_session()
        if not session:
            return ""
        if self.store.is_expired(session):
            try:
                session = renew_token(session)
                self.store.save_session(session)
            except Exception:
                return ""
        return str(session.get("token") or "")

    @Slot(result=str)
    def requestToken(self) -> str:
        token = self.current_token()
        if not token:
            self.loginRequested.emit()
        return token

    @Slot(result=str)
    def handleInvalidToken(self) -> str:
        session = self.store.load_session()
        if session:
            try:
                renewed = renew_token(session)
                self.store.save_session(renewed)
                tok = str(renewed.get("token") or "")
                self.tokenUpdated.emit(tok)
                return tok
            except Exception:
                self.store.clear_session()
        self.tokenUpdated.emit("")
        self.loginRequested.emit()
        return ""

    @Slot(str)
    def openExternal(self, url: str) -> None:
        if url.startswith(("http://", "https://")):
            QDesktopServices.openUrl(QUrl(url))

    @Slot(str, str)
    def setStoreValue(self, key: str, value_json: str) -> None:
        try:
            self.kv[key] = json.loads(value_json)
        except ValueError:
            self.kv[key] = value_json
        self.store.save_notes_store(self.kv)

    @Slot(int, str, str)
    def loginAction(self, state: int, data: str, country_code: str) -> None:
        if state == 1 and data and data != "登录成功":
            self.authCodeReceived.emit(data, country_code or "CN")
        elif state == 2:
            self.statusMessage.emit("已取消登录")
        elif state == 4:
            self.statusMessage.emit(f"账号登录失败：{data or '请重试'}")


class NotesPage(QWebEnginePage):
    authCodeReceived = Signal(str, str)

    def acceptNavigationRequest(self, url: QUrl, nav_type, is_main_frame: bool) -> bool:
        raw = url.toString()
        parsed = parse_logon_callback(raw)
        if parsed:
            code, country = parsed
            self.authCodeReceived.emit(code, country)
            return False
        return super().acceptNavigationRequest(url, nav_type, is_main_frame)

    def createWindow(self, _window_type):
        return self


class NotesWindow(QMainWindow):
    def __init__(self, paths: NativePaths, *, force_login: bool = False):
        super().__init__()
        self.paths = paths
        self.store = AccountSessionStore(paths.config)
        self.setWindowTitle("OPPO 便签 · 云同步")
        self.resize(1040, 720)
        icon_path = PROJECT_ROOT / "ui/assets/logo.png"
        if icon_path.is_file():
            self.setWindowIcon(QIcon(str(icon_path)))

        profile_dir = paths.config / "notes-web-profile"
        profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.profile = QWebEngineProfile("oppo-notes-linux", self)
        self.profile.setPersistentStoragePath(str(profile_dir))
        self.profile.setCachePath(str(profile_dir / "cache"))
        self.profile.setHttpAcceptLanguage("zh-CN,zh;q=0.9")

        self.bridge = NotesBridge(self.store, self)
        self.bridge.loginRequested.connect(self.open_login)
        self.bridge.authCodeReceived.connect(self.on_auth_code)
        self.bridge.statusMessage.connect(self.set_status)
        self._handling_code = False

        self.page = NotesPage(self.profile, self)
        self.page.authCodeReceived.connect(self.on_auth_code)
        self.channel = QWebChannel(self.page)
        self.channel.registerObject("oppoBridge", self.bridge)
        self.page.setWebChannel(self.channel)

        self._install_bridge_script()

        self.view = QWebEngineView(self)
        self.view.setPage(self.page)

        toolbar = QWidget(self)
        toolbar.setStyleSheet("background: #ffffff; border-bottom: 1px solid #ececec;")
        bar = QHBoxLayout(toolbar)
        bar.setContentsMargins(14, 8, 14, 8)
        bar.setSpacing(10)

        self.account_label = QLabel(toolbar)
        self.account_label.setStyleSheet("color: #222222; font-size: 13px; font-weight: 500;")
        self.status_label = QLabel(toolbar)
        self.status_label.setStyleSheet("color: #6f6f6f; font-size: 12px;")

        self.btn_notes = QPushButton("云便签", toolbar)
        self.btn_login = QPushButton("登录 OPPO 账号", toolbar)
        self.btn_refresh = QPushButton("刷新同步", toolbar)
        self.btn_logout = QPushButton("退出账号", toolbar)
        self.btn_browser = QPushButton("浏览器打开", toolbar)
        for btn in (self.btn_notes, self.btn_login, self.btn_refresh, self.btn_logout, self.btn_browser):
            btn.setStyleSheet(
                "QPushButton { background: #f2f3f5; color: #222; border: none; border-radius: 6px; padding: 6px 12px; font-size: 12px; }"
                "QPushButton:hover { background: #e6e8ec; }"
            )
        self.btn_login.setStyleSheet(
            "QPushButton { background: #168bff; color: white; border: none; border-radius: 6px; padding: 6px 12px; font-size: 12px; }"
            "QPushButton:hover { background: #0f7ae5; }"
        )

        self.btn_notes.clicked.connect(self.open_notes)
        self.btn_login.clicked.connect(self.open_login)
        self.btn_refresh.clicked.connect(self.view.reload)
        self.btn_logout.clicked.connect(self.do_logout)
        self.btn_browser.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(DOMESTIC_NOTES_URL)))

        bar.addWidget(self.account_label)
        bar.addWidget(self.status_label, 1)
        bar.addWidget(self.btn_notes)
        bar.addWidget(self.btn_login)
        bar.addWidget(self.btn_refresh)
        bar.addWidget(self.btn_logout)
        bar.addWidget(self.btn_browser)

        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(toolbar)
        layout.addWidget(self.view, 1)
        self.setCentralWidget(container)

        self.refresh_account_header()
        if force_login or not self.bridge.current_token():
            self.open_login()
        else:
            self.open_notes()

    def _install_bridge_script(self):
        self.profile.scripts().clear()
        script = QWebEngineScript()
        script.setName("oppo-notes-bridge")
        script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
        script.setRunsOnSubFrames(True)
        script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        script.setSourceCode(build_bridge_script(self.bridge.current_token(), self.bridge.kv))
        self.profile.scripts().insert(script)

    def refresh_account_header(self):
        session = self.store.load_session()
        logged_in = bool(session and session.get("token"))
        self.account_label.setText(f"OPPO 账号：{self.store.display_name(session)}" if logged_in else "OPPO 账号：未登录")
        self.btn_logout.setVisible(logged_in)
        self.btn_login.setText("切换账号" if logged_in else "登录 OPPO 账号")

    def set_status(self, message: str):
        self.status_label.setText(message)

    def open_notes(self):
        self._install_bridge_script()
        self.set_status("正在加载云便签...")
        self.view.setUrl(QUrl(DOMESTIC_NOTES_URL))

    def open_login(self):
        self._handling_code = False
        self._install_bridge_script()
        self.set_status("请使用欢太 / OPPO 账号扫码或密码登录以启用便签云同步")
        self.view.setHtml(build_login_host_html(), QUrl("https://pcassistant-account-gl.oppo.com/"))

    def on_auth_code(self, code: str, country: str):
        if self._handling_code or not code.strip():
            return
        self._handling_code = True
        self.set_status("已获取授权码，正在换取云同步令牌...")
        try:
            session = exchange_code(code.strip(), country or "CN")
            self.store.save_session(session)
            self._install_bridge_script()
            self.bridge.tokenUpdated.emit(session["token"])
            self.refresh_account_header()
            self.set_status("账号登录成功，正在同步云便签...")
            self.open_notes()
        except Exception as error:
            self._handling_code = False
            self.set_status(f"登录失败：{error}")

    def do_logout(self):
        session = self.store.load_session()
        if session:
            logout_token(session)
        self.store.clear_session()
        self._install_bridge_script()
        self.bridge.tokenUpdated.emit("")
        self.refresh_account_header()
        self.set_status("已退出 OPPO 账号")
        self.open_login()

    def closeEvent(self, event):
        self.view.setPage(None)
        self.page.deleteLater()
        super().closeEvent(event)


def activate_existing_notes(paths: NativePaths, action: str) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(1)
        conn.connect(str(paths.runtime / "notes.sock"))
        conn.sendall((json.dumps({"action": action}) + "\n").encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description="OPPO 互联 Linux 云便签独立窗口")
    parser.add_argument("--login", action="store_true", help="打开并直接进入 OPPO 账号登录页")
    parser.add_argument("--smoke-test", action="store_true", help="自检页面加载与 electronAPI 注入后退出")
    args = parser.parse_args()

    paths = NativePaths.default()
    paths.prepare()

    lock = None
    if not args.smoke_test:
        lock = (paths.runtime / "notes.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                activate_existing_notes(paths, "login" if args.login else "show")
            except OSError:
                pass
            return

    app = QApplication([sys.argv[0]])
    app.setApplicationName("oppo-connect-notes")
    app.setApplicationDisplayName("OPPO 便签")
    window = NotesWindow(paths, force_login=args.login)
    window.show()

    server = QLocalServer(app)
    sock_path = paths.runtime / "notes.sock"
    if not args.smoke_test:
        QLocalServer.removeServer(str(sock_path))
        server.listen(str(sock_path))

        def on_conn():
            conn = server.nextPendingConnection()

            def on_read():
                if not conn.canReadLine():
                    return
                try:
                    req = json.loads(bytes(conn.readLine()))
                    if req.get("action") == "login":
                        window.open_login()
                    window.showNormal()
                    window.raise_()
                    window.activateWindow()
                except ValueError:
                    pass
                conn.disconnectFromServer()

            conn.readyRead.connect(on_read)
            conn.disconnected.connect(conn.deleteLater)

        server.newConnection.connect(on_conn)

    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    signal.signal(signal.SIGINT, lambda *_: app.quit())

    result = {"success": False}
    if args.smoke_test:
        def check_page():
            window.page.runJavaScript(
                "JSON.stringify({hasElectronAPI: !!window.electronAPI, hasJsFun: !!window.jsFun, lang: window.electronAPI && window.electronAPI.getLang(), url: location.href})",
                on_js_result,
            )

        def on_js_result(raw):
            try:
                info = json.loads(raw) if isinstance(raw, str) else {}
            except ValueError:
                info = {}
            result.update(info)
            result["success"] = bool(info.get("hasElectronAPI") and info.get("hasJsFun"))
            print(json.dumps(result, ensure_ascii=False), flush=True)
            app.quit()

        QTimer.singleShot(4500, check_page)

    code = app.exec()
    if not args.smoke_test:
        server.close()
        QLocalServer.removeServer(str(sock_path))
    if args.smoke_test and not result["success"]:
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()

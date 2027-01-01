"""Official chat web view. No local model or cloud-device permissions are inherited."""
import json
import time

from PySide6.QtCore import QFile, QIODevice, QObject, Property, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6 import QtWebChannel  # Register the embedded qwebchannel.js resource.

CHAT = "https://xiaobu.coloros.com/chat?activate_type=30003"


def chat_url(raw):
    url = QUrl(raw, QUrl.ParsingMode.StrictMode)
    return (url.isValid() and url.scheme() == "https" and url.authority() == "xiaobu.coloros.com"
            and url.path(QUrl.ComponentFormattingOption.FullyEncoded) in ("/chat", "/chat/"))


def external_url(raw):
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or any(ord(c) < 32 for c in raw):
        return None
    url = QUrl(raw, QUrl.ParsingMode.StrictMode)
    if (url.isValid() and url.scheme() == "https" and url.host() and not url.userInfo()
            and "@" not in url.authority() and url.port(443) == 443):
        return url


def account_scope(session):
    """A stable account identity when available, in memory only."""
    user = session.get("user") if isinstance(session, dict) else None
    if not isinstance(user, dict):
        return ""
    return str(user.get("ssoId") or "")


def bridge_script(token, dark, width):
    """Return a DocumentCreation script in memory, scoped to the trusted top frame."""
    qfile = QFile(":/qtwebchannel/qwebchannel.js")
    if not qfile.open(QIODevice.OpenModeFlag.ReadOnly):
        raise RuntimeError("Qt WebChannel unavailable")
    channel = bytes(qfile.readAll()).decode("utf-8")
    qfile.close()
    prefix = r"""
(function() {
  'use strict';
  if (window !== window.top || location.origin !== "https://xiaobu.coloros.com" ||
      (location.pathname !== "/chat" && location.pathname !== "/chat/")) return;
"""
    values = json.dumps([token, "dark" if dark else "light", max(0, min(width, 1024))])
    return prefix + channel + "\n  let [token, mode, sidebar] = " + values + r""";
  const listeners = new Set();
  let resolveHost;
  const host = new Promise(resolve => { resolveHost = resolve; });
  function link(value) {
    const url = typeof value === 'string' ? value : value && (value.url || value.src);
    if (typeof url === 'string') host.then(h => h.preview(url));
  }
  function invalid() {
    token = '';
    return host.then(h => { h.invalid(); return ''; });
  }
  const api = Object.freeze({
    getToken: () => token, getTokenAsync: async () => token, toLogin: () => {},
    getLang: () => 'zh-CN', getThemeMode: () => mode,
    invalidToken: invalid, invalidTokenAsync: invalid,
    picPreview: link, openExternalLink: link,
    onChangeLang: () => {}, showMasked: () => {}, stopDrag: () => {},
    getSidebarWidth: async () => sidebar,
    xiaobuCloseWindow: () => host.then(h => h.leave()),
    onChangeTheme: cb => { if (typeof cb === 'function') listeners.add(cb); },
    setStoreValue: (k,v) => {
      try { sessionStorage.setItem('pcchat.' + k, JSON.stringify(v)); } catch (_) {}
    },
    getStoreValue: k => {
      try { return JSON.parse(sessionStorage.getItem('pcchat.' + k)); } catch (_) { return null; }
    },
    logger: {debug() {}, info() {}, error() {}}
  });
  Object.defineProperty(window, 'electronAPI', {value: api});
  if (window.qt && qt.webChannelTransport) {
    new QWebChannel(qt.webChannelTransport, channel => {
      const native = channel.objects.xiaobuHost;
      native.appearance.connect((theme, width) => {
        sidebar = width;
        if (mode !== theme) {
          mode = theme;
          listeners.forEach(callback => { try { callback(mode); } catch (_) {} });
        }
      });
      resolveHost(native);
    });
  }
})();
"""


class ChatChannel(QObject):
    """The only object registered with WebChannel. No account getters or file access."""
    appearance = Signal(str, int)

    def __init__(self, host):
        super().__init__(host)
        self.host = host

    @Slot()
    def invalid(self):
        self.host.renew()

    @Slot()
    def leave(self):
        self.host.close()

    @Slot(str)
    def preview(self, raw):
        self.host.preview(raw)


class AssistantWeb(QObject):
    changed = Signal()
    refresh = Signal()
    linkRequested = Signal(str)

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._bridge = ChatChannel(self)
        self._token = self._scope = self._pending_url = ""
        self._last_renew = 0.

    bridge = Property(QObject, lambda self: self._bridge, constant=True)
    active = Property(bool, lambda self: bool(self._token), notify=changed)
    url = Property(str, lambda self: CHAT, constant=True)

    @Slot()
    def start(self):
        session = self.ui.account_store.load_session()
        if self.ui.account_store.is_expired(session):
            self.ui.openAccountLogin()
            return
        self._scope = account_scope(session)
        self._token = str(session["token"])
        self.changed.emit()

    @Slot()
    def close(self):
        if self._token:
            self._token = self._scope = self._pending_url = ""
            self.changed.emit()

    def check_account(self, session):
        if not self.active:
            return
        if self.ui.account_store.is_expired(session) or account_scope(session) != self._scope:
            self.close()
        elif self._token != session["token"]:
            if not self._scope:
                self.close()
                return
            self._token = str(session["token"])
            self.refresh.emit()

    @Slot(bool, int, result=str)
    def script(self, dark, sidebar):
        if not self.active:
            return ""
        session = self.ui.account_store.load_session()
        if (self.ui.account_store.is_expired(session) or self._token != session["token"]
                or account_scope(session) != self._scope):
            return ""
        return bridge_script(self._token, dark, sidebar)

    @Slot(bool, int)
    def appearance(self, dark, width):
        self._bridge.appearance.emit("dark" if dark else "light", width)

    def renew(self):
        if not self.active or self.ui.notesBridge.busy:
            return
        session = self.ui.account_store.load_session()
        if not session or session["token"] != self._token:
            self.close()
            return
        if self._last_renew and time.monotonic() - self._last_renew < 60:
            self.close()
            self.ui.toast.emit("小布登录状态失效，请重新登录")
            return
        self._last_renew = time.monotonic()
        self.ui.notesBridge.handleInvalidToken()

    @Slot(str, result=bool)
    def accepts(self, raw):
        return self.active and chat_url(raw)

    @Slot(str)
    def preview(self, raw):
        url = external_url(raw)
        if self.active and url and not self._pending_url:
            self._pending_url = url.toString(QUrl.ComponentFormattingOption.FullyEncoded)
            self.linkRequested.emit(self._pending_url)

    @Slot(bool)
    def confirmExternal(self, accepted):
        raw, self._pending_url = self._pending_url, ""
        if self.active and accepted and (url := external_url(raw)):
            if not QDesktopServices.openUrl(url):
                self.ui.toast.emit("无法打开浏览器")

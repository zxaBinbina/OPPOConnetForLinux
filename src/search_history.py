"""Account-scoped, opt-in persistence for explicitly submitted search terms."""
from hashlib import sha256
import json
import stat

from PySide6.QtCore import QObject, Property, Signal, Slot

from native_backend import save_private_json

SESSION, SAVED, OFF = range(3)


def _scope(session):
    if not session:
        return "local"
    user = session.get("user") if isinstance(session, dict) else None
    identity = user.get("ssoId") if isinstance(user, dict) else None
    if type(identity) not in (str, int) or not identity:
        # No stable identity: never persist or carry a draft across two logins.
        return ("temporary", session.get("token") if isinstance(session, dict) else None)
    return sha256(f"search-history-{identity}".encode(errors="surrogatepass")).hexdigest()


def _clean(term):
    if not isinstance(term, str):
        return ""
    term = term.strip()
    if len(term) > 200 or any(ord(char) < 32 or 0xd800 <= ord(char) <= 0xdfff for char in term):
        return ""
    return term


class SearchHistory(QObject):
    changed = Signal()
    accountChanged = Signal()

    def __init__(self, owner):
        super().__init__(owner)
        self.ui = owner
        self._account = None
        self.check_account(owner.account_store.load_session())

    mode = Property(int, lambda self: self._mode, notify=changed)
    recent = Property("QStringList", lambda self: list(self._terms), notify=changed)

    def check_account(self, session):
        scope = _scope(session)
        if scope == self._account:
            return False
        self._account = scope
        self._path = self.ui.paths.config / f"search-history-{scope}.json" if isinstance(scope, str) else None
        self._mode = SESSION
        self._terms = []
        if self._path:
            self._load()
        self.changed.emit()
        self.accountChanged.emit()
        return True

    def _load(self):
        try:
            info = self._path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 16384:
                return
            state = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                return
            if state.get("mode") == "off":
                self._mode = OFF
            elif state.get("mode") == "saved" and isinstance(state.get("terms"), list):
                self._mode = SAVED
                self._terms = list(dict.fromkeys(filter(None, map(_clean, state["terms"]))))[:10]
        except (ValueError, OSError, RecursionError):
            pass

    def _update(self, mode, terms):
        if self.check_account(self.ui.account_store.load_session()):
            return
        if self._path is None and mode == SAVED:
            self.ui.toast.emit("无法识别当前账号，本次搜索记录仅在内存中保留")
            self.changed.emit()
            return
        try:
            if mode == SAVED:
                save_private_json(self._path, {"mode": "saved", "terms": terms})
            elif self._path and mode != self._mode:
                if mode == OFF:
                    save_private_json(self._path, {"mode": "off"})
                else:
                    self._path.unlink(missing_ok=True)
            self._mode, self._terms = mode, terms
        except (OSError, UnicodeError):
            self.ui.toast.emit("无法更新本机搜索记录，请检查配置目录权限")
        self.changed.emit()

    @Slot(int)
    def setMode(self, mode):
        if mode in (SESSION, SAVED, OFF) and mode != self._mode:
            self._update(mode, [] if mode == OFF else self._terms)

    @Slot(str)
    def record(self, term):
        value = _clean(term)
        if value and self._mode != OFF:
            self._update(self._mode, [value, *(t for t in self._terms if t != value)][:10])

    @Slot(str)
    def forget(self, term):
        if term in self._terms:
            self._update(self._mode, [t for t in self._terms if t != term])

    @Slot()
    def clear(self):
        self._update(self._mode, [])

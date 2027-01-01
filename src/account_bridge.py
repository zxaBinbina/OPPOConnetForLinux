"""One asynchronous Heytap account session shared by the client and cloud notes."""
from concurrent.futures import ThreadPoolExecutor
import json
import time

from PySide6.QtCore import QObject, Signal, Slot

from oppo_account import AccountSessionStore, exchange_code, logout_token, renew_token


class AccountBridge(QObject):
    tokenUpdated = Signal(str)
    loginRequested = Signal()
    loginCompleted = Signal()
    statusMessage = Signal(str)
    busyChanged = Signal(bool)
    _completed = Signal(int, str, object, str)

    def __init__(self, store: AccountSessionStore, on_account_changed, parent=None):
        super().__init__(parent)
        self.store = store
        self.kv = store.load_notes_store()
        self.on_account_changed = on_account_changed
        self.busy = False
        self._closed = False
        self._generation = 0
        self._selected_note = None
        self._retry_after = 0.0
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="oppo-account")
        self._completed.connect(self._finish)

    def _submit(self, operation, function, *args):
        if self.busy or self._closed:
            return False
        self.busy = True
        self.busyChanged.emit(True)
        generation = self._generation
        future = self._executor.submit(function, *args)
        def completed(result):
            try:
                session, error = result.result(), ""
            except Exception as exception:
                session, error = None, str(exception)
            if not self._closed:
                self._completed.emit(generation, operation, session, error)
        future.add_done_callback(completed)
        return True

    @Slot(int, str, object, str)
    def _finish(self, generation, operation, session, error):
        if generation != self._generation:
            return
        self.busy = False
        self.busyChanged.emit(False)
        if error:
            self._retry_after = time.monotonic() + 60
            self.statusMessage.emit(f"账号{'登录' if operation == 'exchange' else '续期'}失败：{error}")
            self.on_account_changed()
            if operation == "renew":
                self.loginRequested.emit()
            return
        try:
            self.store.save_session(session)
        except OSError as exception:
            self.statusMessage.emit(f"无法保存账号登录状态：{exception}")
            return
        self._retry_after = 0
        self.tokenUpdated.emit(session["token"])
        self.on_account_changed()
        self.statusMessage.emit("OPPO 账号登录成功" if operation == "exchange" else "OPPO 账号登录状态已更新")
        self.loginCompleted.emit()

    def complete_code(self, code: str, country: str = "CN") -> bool:
        return bool(code.strip()) and self._submit("exchange", exchange_code, code.strip(), country or "CN")

    def renew_if_needed(self):
        session = self.store.load_session()
        if session and self.store.is_expired(session) and time.monotonic() >= self._retry_after:
            self._submit("renew", renew_token, session)

    def current_token(self) -> str:
        session = self.store.load_session()
        if self.store.is_expired(session):
            self.renew_if_needed()
            return ""
        return str(session["token"])

    @Slot(result=str)
    def requestToken(self) -> str:
        token = self.current_token()
        if not token and not self.busy:
            self.loginRequested.emit()
        return token

    @Slot(result=str)
    def handleInvalidToken(self) -> str:
        session = self.store.load_session()
        if session:
            self._submit("renew", renew_token, session)
        else:
            self.loginRequested.emit()
        return ""

    def select_result(self, record, account):
        self._selected_note = (account, record, time.monotonic() + 45)

    @Slot(result=str)
    def takeSearchResult(self):
        selection, self._selected_note = self._selected_note, None
        if selection and selection[2] > time.monotonic() and self.current_token() == selection[0]:
            return json.dumps(selection[1], ensure_ascii=False)
        return ""

    def logout(self):
        self._selected_note = None
        session = self.store.load_session()
        self._generation += 1
        self.busy = False
        self.busyChanged.emit(False)
        self.store.clear_session()
        self.tokenUpdated.emit("")
        self.on_account_changed()
        if session:
            self._executor.submit(logout_token, session)

    @Slot(str)
    def openExternal(self, url: str) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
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
            self.complete_code(data, country_code or "CN")
        elif state == 2:
            self.statusMessage.emit("已取消登录")
        elif state == 4:
            self.statusMessage.emit(f"账号登录失败：{data or '请重试'}")

    def close(self):
        self._closed = True
        self._generation += 1
        self._executor.shutdown(wait=False, cancel_futures=True)

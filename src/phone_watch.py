"""Coalesce Android file observer hints; always fetch the real list again."""
from time import monotonic
import secrets

from PySide6.QtCore import QObject, Property, Signal, Slot
from PySide6.QtNetwork import QLocalSocket


class FileWatch(QObject):
    changed = Signal()
    dirty = Property(bool, lambda self: self._listing, notify=changed)

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._active = self._held = False
        self._lease = None
        self._listing = self._counts = False
        self._next = self._renew = 0

    @Slot(bool, bool)
    def view(self, active, held):
        self._active, self._held = active, held
        if not active:
            if not self.ui.editChecks.observing():
                self.reset()
            else:
                self.refreshed()
                self._counts = False

    def reset(self):
        if self._lease and self.ui.running and self._lease[:2] == (self.ui._active_device, self.ui._selection):
            self.ui.command(f"file_watch {self._lease[1]} {self._lease[2]} off")
        self._lease = None
        self._counts = False
        self._next = self._renew = 0
        self.refreshed()

    def refreshed(self):
        if self._listing:
            self._listing = False
            self.changed.emit()

    def handle(self, message):
        if message.get("api") != "file.recently.list":
            return False
        ui = self.ui
        folders = message.get("changedFolders")
        if (not self._lease or not ui.managementReady or self._lease[:2] != (ui._active_device, ui._selection)
                or not isinstance(message.get("deviceId"), str) or message["deviceId"].casefold() != ui._active_device
                or type(message.get("selection")) is not int or message["selection"] != ui._selection
                or not isinstance(folders, list) or not 1 <= len(folders) <= 4
                or not all(isinstance(v, str) and v.startswith("/storage/") and len(v) <= 4096 for v in folders)):
            return True
        # No event data ever goes into the actual model, transfer or editor.
        ui.editChecks.invalidate(folders)
        ui.albumFolders.invalidate(folders)
        if not self._active:
            return True
        now = monotonic()
        if not self._counts:
            self._since = now
        self._counts = True
        if not self._listing and (ui.fileCategory or ui.remotePath in folders):
            self._listing = True
            self.changed.emit()
        self._quiet = min(now + .65, self._since + 3)
        return True

    def tick(self, state):
        ui = self.ui
        if not ((self._active or ui.editChecks.observing()) and ui.connected and ui.multiDevice and ui.managementReady and ui._active_device
                and type(ui._selection) is int and type(state.get("file_watch_api")) is int
                and state["file_watch_api"] == 1 and ui.oshare.state() == QLocalSocket.ConnectedState):
            self.reset()
            return
        now = monotonic()
        if not self._lease or self._lease[:2] != (ui._active_device, ui._selection):
            self.reset()
            self._lease = (ui._active_device, ui._selection, secrets.token_hex(8))
        if now >= self._renew:
            self._renew = now + 7
            if not ui.command(f"file_watch {self._lease[1]} {self._lease[2]} on"):
                self._renew = now + 12
        if (not (self._counts or self._listing) or now < max(self._next, self._quiet)
                or ui.loading or ui.fileBusy or ui.searchWord or ui.fileMetadata.detail):
            return
        if self._counts:
            self._counts = False
            ui.fileMetadata.refresh()
            self._next = now + 2
        if self._listing and not self._held:
            # request_files revalidates device, selection and capability.
            self._next = now + 2
            if ui.request_files(ui.pageNumber):
                self.refreshed()

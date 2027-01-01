"""Opt-in mirror window placement. No KWin package or rule is installed."""
import os
from pathlib import Path
import re
import threading
import time

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

PLUGIN = "oppo-connect-mirror-windows-v1"
SCRIPT = Path(__file__).resolve().with_name("cast_window_kwin.js")
SERVICE = "org.kde.KWin"
API = "org.kde.kwin.Scripting"


def backend():
    if not isinstance(QGuiApplication.instance(), QGuiApplication):
        return ""
    platform = QGuiApplication.platformName()
    if platform.startswith("wayland") and "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":"):
        return "kwin"
    return "x11" if platform == "xcb" else ""


def load_script():
    from PySide6.QtDBus import QDBus, QDBusConnection, QDBusMessage
    bus = QDBusConnection.sessionBus()

    def call(interface, method, *values, path="/Scripting"):
        message = QDBusMessage.createMethodCall(SERVICE, path, interface, method)
        message.setArguments(list(values))
        message.setAutoStartService(False)
        result = bus.call(message, QDBus.CallMode.Block, 1200)
        if result.type() != QDBusMessage.MessageType.ReplyMessage:
            raise OSError("KWin scripting unavailable")
        args = result.arguments()
        return args[0] if args else None

    if call(API, "isScriptLoaded", PLUGIN):
        return
    # KWin may assign a new script a number already in use after unloading a
    # lower-numbered script. Never invoke run() on a pre-existing object.
    info = call("org.freedesktop.DBus.Introspectable", "Introspect")
    if not isinstance(info, str) or not SCRIPT.is_file():
        raise OSError("Missing KWin interface")
    existing = {int(n) for n in re.findall(r'<node\s+name="Script([0-9]+)"', info)}
    index = call(API, "loadScript", str(SCRIPT), PLUGIN)
    if type(index) is not int or index < 0:
        if call(API, "isScriptLoaded", PLUGIN):
            return  # another viewer just loaded this script
        raise OSError("Failed to load KWin script")
    try:
        if index in existing:
            raise OSError("KWin script number in use")
        call("org.kde.kwin.Script", "run", path=f"/Scripting/Script{index}")
    except OSError:
        call(API, "unloadScript", PLUGIN)
        raise


class WindowOptions(QObject):
    """The only exported method is a read-only, three-bit local status."""

    def __init__(self, manager):
        super().__init__(manager)
        self.manager = manager

    @Slot(result=int)
    def options(self):
        manager = self.manager
        manager.last_check = time.monotonic()
        if not manager.flags:
            return 0
        win = manager.window
        blocked = (manager.last_check < manager.keep_open_until or win.canvas.dragging
                   or win._drop_owner is not None or win._drop_review is not None
                   or QApplication.activePopupWidget() or QApplication.activeModalWidget())
        return manager.flags | (4 if blocked else 0)


class WindowPlacement(QObject):
    finished = Signal(bool)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.mode = backend()
        self.flags = 0
        self.source = WindowOptions(self)
        self.bus = None
        self.name = f"local.oppo.Mirror.p{os.getpid()}"
        self.last_check = self.keep_open_until = self.requested = 0
        self.loading = self.reported = False
        self.finished.connect(self._loaded)

    def apply(self, top, hide):
        current = int(top) | (2 if hide else 0)
        if self.flags == current:
            return
        self.flags = current
        self.reported = False
        if self.mode == "x11":
            window = self.window
            if bool(window.windowFlags() & Qt.WindowStaysOnTopHint) != top:
                visible, state, pos = window.isVisible(), window.windowState(), window.pos()
                window.setWindowFlag(Qt.WindowStaysOnTopHint, top)
                window.move(pos)
                window.setWindowState(state)
                if visible:
                    window.show()
            return
        if self.mode != "kwin" or not current or self.loading:
            return
        self.keep_open()
        self.requested = time.monotonic()
        if self.bus is None:
            try:
                from PySide6.QtDBus import QDBusConnection
                bus = QDBusConnection.sessionBus()
                if not bus.registerService(self.name):
                    raise OSError()
                if not bus.registerObject("/Mirror", "local.oppo.Mirror", self.source,
                                          QDBusConnection.RegisterOption.ExportNonScriptableSlots):
                    bus.unregisterService(self.name)
                    raise OSError()
                self.bus = bus
            except (ImportError, OSError, RuntimeError):
                self._loaded(False)
                return
        self.loading = True
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self):
        try:
            load_script()
            ok = True
        except (ImportError, OSError, RuntimeError, ValueError):
            ok = False
        try:
            self.finished.emit(ok)
        except RuntimeError:
            pass  # window already closed

    def _loaded(self, ok):
        self.loading = False
        if not ok and self.flags:
            self.reported = True
            self.window.status_label.setText("未能启用 KWin 置顶或贴边隐藏")

    def keep_open(self):
        self.keep_open_until = time.monotonic() + 2

    def check(self):
        if (self.flags and self.mode == "kwin" and not self.reported and not self.loading
                and time.monotonic() - max(self.requested, self.last_check) > 5):
            self._loaded(False)

    def close(self):
        self.flags = 0
        if self.bus is not None:
            self.bus.unregisterObject("/Mirror")
            self.bus.unregisterService(self.name)
            self.bus = None

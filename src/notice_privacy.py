"""Withdraw Qt notifications before the native desktop stream can begin."""
import fcntl
import os
import stat
import time

from PySide6.QtCore import QTimer


def _open(path, create=False):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    fd = os.open(path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("无效的屏幕共享状态")
    return fd


def _lock(fd, mode):
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        # A simultaneous probe from the backend is very short lived.
        time.sleep(0)
        fcntl.flock(fd, mode | fcntl.LOCK_NB)


def sharing(runtime):
    try:
        fd = _open(runtime / "screen-sharing.lock")
        try:
            _lock(fd, fcntl.LOCK_EX)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return False


class NoticePrivacy:
    def __init__(self, ui):
        self.ui = ui
        self.fd = None
        self.retired = {}
        self.stopped = False
        self.timer = QTimer(ui)
        self.timer.setInterval(150)
        self.timer.timeout.connect(self.check)
        self.release = QTimer(ui)
        self.release.setSingleShot(True)
        self.release.setInterval(100)
        self.release.timeout.connect(self.close)
        ui.notificationsChanged.connect(self._displayed)
        ui.screenChanged.connect(self.check)
        ui.remoteChanged.connect(self.check)

    def close(self):
        self.timer.stop()
        self.release.stop()
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def shutdown(self):
        if self.stopped:
            return
        self.stopped = True
        self.ui.notificationsChanged.disconnect(self._displayed)
        self.ui.screenChanged.disconnect(self.check)
        self.ui.remoteChanged.disconnect(self.check)
        self.close()

    def _displayed(self):
        if not self.ui.notifications:
            self.timer.stop()
            # Let QML close reply panels and render before releasing the lease.
            if self.fd is not None:
                self.release.start()
            return
        self.release.stop()
        if self.fd is None:
            try:
                self.fd = _open(self.ui.paths.runtime / "phone-notices.lock", True)
                _lock(self.fd, fcntl.LOCK_SH)
            except (OSError, ValueError):
                self.close()
                self.ui.update(self.ui.notificationsChanged, notifications=[])
                return
        self.timer.start()
        self.check()

    @staticmethod
    def _key(row):
        # Legacy snapshots have no token. Do not retain the actual text.
        return row.get("token") or hash(tuple(row.get(k) for k in ("kind", "app", "title", "body")))

    def _retire(self, notices):
        for row in notices:
            key = self._key(row)
            self.retired.pop(key, None)
            self.retired[key] = None
        # Keep several generations across empty polls and preference toggles.
        while len(self.retired) > 384:
            self.retired.pop(next(iter(self.retired)))

    def check(self):
        if self.stopped:
            return True
        ui = self.ui
        hidden = ui.hideWhileSharing and (ui.expandActive or ui.remoteActive and not ui.remoteFileOnly
                                          or sharing(ui.paths.runtime))
        if hidden:
            self._retire(ui.notifications)
            ui.update(ui.notificationsChanged, notifications=[], noticesPaused=True)
        elif ui.noticesPaused:
            ui.update(ui.notificationsChanged, noticesPaused=False)
        return hidden

    def filter(self, notices):
        # A previous snapshot from an older backend must not resurrect a
        # notification, a reply, or a verification-code action after sharing.
        if self.check():
            self._retire(notices)
            return []
        return [n for n in notices if self._key(n) not in self.retired]

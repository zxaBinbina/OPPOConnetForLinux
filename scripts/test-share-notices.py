#!/usr/bin/env python3
"""Exercise the Qt/native capture handover without an actual desktop or phone."""
import fcntl
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time

from PySide6.QtCore import QCoreApplication, QObject, Signal

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from native_backend import NativePaths
from notice_privacy import NoticePrivacy, sharing


class TestClient(QObject):
    notificationsChanged = Signal()
    remoteChanged = Signal()
    screenChanged = Signal()
    remoteActive = remoteFileOnly = expandActive = noticesPaused = False
    hideWhileSharing = True

    def __init__(self, paths):
        super().__init__()
        self.paths = paths
        self.notifications = []
        self.privacy = NoticePrivacy(self)

    def update(self, signal, **data):
        if any(getattr(self, k) != value for k, value in data.items()):
            self.__dict__.update(data)
            signal.emit()


def exercise(root, app):
    paths = NativePaths(root / "config", root / "run", root / "downloads",
                        ROOT / "dist/native/oplus-connectd", root / "backend.log")
    paths.prepare()
    runtime = paths.runtime
    ui = TestClient(paths)
    env = dict(HOME=str(root), PATH=os.defpath, XDG_RUNTIME_DIR=str(runtime), OPPO_RUNTIME_DIR=str(runtime),
               OPPO_CONFIG_DIR=str(paths.config), DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/no-bus",
               PIPEWIRE_REMOTE="absent-test-remote", PULSE_SERVER="unix:/dev/null", TOKIO_WORKER_THREADS="2")

    def wait_until(event):
        end = time.monotonic() + 8
        while not event():
            if time.monotonic() > end:
                raise TimeoutError("Test state not reached")
            app.processEvents()
            time.sleep(.01)

    ui.update(ui.notificationsChanged, notifications=[dict(token="example")])
    assert ui.privacy.fd is not None
    with (runtime / "phone-notices.lock").open("r") as other:
        for protect, stuck in ((True, False), (True, True), (False, False)):
            fcntl.flock(other, fcntl.LOCK_SH)
            paths.save_preferences(clipboard=True, notifications=True, hide_while_sharing=protect)
            ui.hideWhileSharing = protect
            ui.update(ui.notificationsChanged, notifications=[dict(token="example")])
            with subprocess.Popen([str(paths.binary), "--remote-media"], env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
                try:
                    child.stdin.write(b'{"action":"start","fps":25,"bitrate":2000}\n')
                    child.stdin.flush()
                    if protect:
                        wait_until(lambda: sharing(runtime))
                        wait_until(lambda: ui.privacy.fd is None)
                        assert not ui.notifications and ui.noticesPaused
                        assert not select.select([child.stdout], [], [], .2)[0]
                        if stuck:
                            assert not select.select([child.stdout], [], [], 3)[0]
                        else:
                            fcntl.flock(other, fcntl.LOCK_UN)
                    assert select.select([child.stdout], [], [], 10)[0]
                    # The process has no desktop or session bus. Acquisition
                    # must fail, and its sharing state must be released.
                    assert json.loads(child.stdout.readline()) == {
                        "event": "error", "message": "RemoteDesktopPermissionOrCaptureFailed"}
                    assert not sharing(runtime)
                    assert bool(ui.notifications) != protect
                    child.stdin.write(b'{"action":"shutdown"}\n')
                    child.stdin.flush()
                    assert child.wait(timeout=5) == 0
                finally:
                    if child.poll() is None:
                        child.kill()
    ui.privacy.shutdown()
    print("OK: protected and opted-out capture, Qt handover, dismissal timeout and denied Portal")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="test-oppo-share-") as directory:
        exercise(Path(directory), QCoreApplication(["share-notices-test"]))

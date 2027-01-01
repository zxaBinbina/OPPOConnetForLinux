"""Session-local desktop services. Never handle login credentials or unlock a session."""
from concurrent.futures import ThreadPoolExecutor
import subprocess
from threading import Event
import time

from remote_clipboard import TextClipboard
from remote_cloud import compact_json


class ScreenSaver:
    """Use the desktop's own authentication UI. Unknown status disables clipboard access."""

    @staticmethod
    def call(method):
        if method not in ("GetActive", "Lock", "SimulateUserActivity"):
            raise ValueError("unsupported screen saver operation")
        for path in ("/ScreenSaver", "/org/freedesktop/ScreenSaver"):
            try:
                return subprocess.run(
                    ["busctl", "--user", "call", "org.freedesktop.ScreenSaver", path,
                     "org.freedesktop.ScreenSaver", method], check=True, capture_output=True, timeout=.3,
                ).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                continue
        return None

    def locked(self):
        return {b"b true": True, b"b false": False}.get(self.call("GetActive"))


def lock_action(command):
    body = command.get("body")
    body = body if isinstance(body, dict) else {}
    for key in (command.get("command"), body.get("dateTransType"), body.get("type")):
        if isinstance(key, str) and key.lower() in ("quicklogin", "querylockstatus"):
            return key.lower()
    return ""


def lock_result(action, request_id, locked):
    """Only report a successful *query*. Linux system authentication stays local."""
    if action == "querylockstatus" and locked is not None:
        return {"requestId": request_id, "result": "success", "code": 0, "msg": "",
                "isLocked": locked, "isNoPasswordKnown": False, "errorCode": 0, "errorReason": ""}
    if locked is None:
        code, reason, message = 4, "QUERY_LOCK_STATUS_FAILED", "Screen lock status unavailable"
    elif not locked:
        code, reason, message = 1, "PC_NOT_LOCKED", "PC is not locked"
    else:
        code, reason, message = 7, "SYSTEM_AUTH_REQUIRED", "Authenticate on the Linux lock screen"
    return {"requestId": request_id, "result": "failed", "code": code, "msg": message,
            "errorCode": code, "errorReason": reason}


class DesktopServices:
    """Poll on one bounded worker so a slow compositor never stalls the media socket."""

    def __init__(self, *, clipboard=None, screen=None, unlock_prompt=False, lock_after_end=False, privacy=None,
                 clock=time.monotonic):
        self.clock = clock
        self.screen = screen or ScreenSaver()
        self.privacy = privacy
        self.unlock_prompt, self.lock_after_end = unlock_prompt, lock_after_end
        self.clipboard = clipboard if clipboard and clipboard.acquire() else None
        self.protocol = TextClipboard(clock)
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="remote-desktop")
        self.pending = None
        self.next_poll = self.next_prompt = 0
        self.locked = self.reported = None
        self.sampled = 0
        self.control = self.had_control = self.prompt = False
        self.interval = Event()
        self.closed = False

    def set_control(self, allowed):
        if self.control == allowed:
            return
        self.interval.set()
        self.interval = Event()
        self.control = allowed
        self.had_control |= allowed
        self.prompt = False
        self.protocol.reset()
        self.next_poll = 0

    def status(self):
        if not self.closed and self.clock() - self.sampled < 2:
            return self.locked
        return None

    def request_prompt(self):
        if (self.control and self.unlock_prompt and self.status() is True and self.clock() >= self.next_prompt):
            self.prompt = True
            self.next_prompt = self.clock() + 5
            self.next_poll = 0

    def _poll(self, interval, control, prompt, incoming):
        locked = self.screen.locked()
        if control and not interval.is_set():
            if locked is True and prompt:
                self.screen.call("SimulateUserActivity")
            if self.clipboard and locked is False:
                try:
                    if incoming is not None:
                        self.clipboard.write(incoming)
                        return locked, incoming, True
                    return locked, self.clipboard.read(), False
                except (OSError, subprocess.SubprocessError, UnicodeError):
                    pass
        return locked, None, False

    def tick(self, *, controlling=None):
        if self.closed:
            return
        now = self.clock()
        if self.pending and self.pending.done():
            result, self.pending = self.pending, None
            if not self.sample_interval.is_set():
                self.locked, text, wrote = result.result()
                self.sampled = self.sample_start
                if not self.control or self.status() is not False or text is None:
                    self.protocol.reset()
                elif wrote:
                    self.protocol.previous = text
                else:
                    self.protocol.observe(text)
        if self.status() is not False:
            self.protocol.reset()
        if self.privacy:
            # Temporary input suspension during a video change must not reveal
            # the local desktop while the same controller is still authorized.
            authorized = self.control if controlling is None else controlling
            self.privacy.tick(authorized and self.status() is False)
        if not self.pending and now >= self.next_poll:
            self.next_poll = now + (.45 if self.clipboard and self.control else 1)
            incoming, self.protocol.to_write = self.protocol.to_write, None
            self.sample_interval, self.sample_start = self.interval, now
            self.pending = self.worker.submit(self._poll, self.interval, self.control, self.prompt, incoming)
            self.prompt = False

    def receive(self, message):
        if self.control and self.status() is False:
            self.protocol.receive(message)

    def request_privacy(self, enabled, channel):
        if not self.privacy or self.closed or enabled and (not self.control or self.status() is not False):
            return False
        return self.privacy.request(enabled, channel)

    def changed_report(self):
        locked = self.status()
        if locked is None or self.reported == locked:
            return None
        self.reported = locked
        return compact_json({"dateTransEvent": "report", "dateTransType": "lockStatusChange",
                             "dateTransMsgBody": {"isLocked": locked, "isNoPasswordKnown": False}}).encode()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.interval.set()
        self.protocol.reset()
        if self.privacy:
            self.privacy.close()
        self.worker.shutdown(wait=True, cancel_futures=True)
        if self.clipboard:
            self.clipboard.close()
        if self.had_control and self.lock_after_end:
            self.screen.call("Lock")

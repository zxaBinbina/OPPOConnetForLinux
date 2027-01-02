"""Recheck Android file metadata before writing back an edited local copy.

The phone has no conditional-write primitive. A changed, missing, or
unreadable source suspends the watch without removing either copy.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import os
from pathlib import Path, PurePosixPath
import secrets
import stat
import time

from PySide6.QtCore import QObject, Property, Signal, Slot

from native_backend import independent_upload
from phone_files import management_request, storage_path
from phone_metadata import read_details
from transfer_queue import ACTIVE


def _stamp(s):
    if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
        raise ValueError("本机副本已被替换或链接")
    return s.st_dev, s.st_ino, s.st_ctime_ns, s.st_mtime_ns, s.st_size


def stamp(path):
    return _stamp(path.lstat())


def file_digest(path, expected):
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        if _stamp(os.fstat(handle.fileno())) != expected:
            raise ValueError("本机副本已被替换")
        for block in iter(lambda: handle.read(262144), b""):
            digest.update(block)
        if _stamp(os.fstat(handle.fileno())) != expected or stamp(path) != expected:
            raise ValueError("读取时本机副本又有修改")
    return digest.hexdigest()


def version_api(state):
    for name, value in (("edit_guard_api", 2), ("file_watch_api", 1)):
        if type(state.get(name)) is int and state[name] == 1:
            return value
    return 0


def source_time(row):
    """Compare like-for-like with OShare's phone-local second resolution."""
    seconds = int(row.get("mtime", 0))
    label = row.get("modified", "")
    if seconds and isinstance(label, str) and len(label) == 16 and not row.get("minuteOnly"):
        try:
            minute = datetime.fromisoformat(label.replace("/", "-")).timestamp()
            seconds = int(minute) + seconds % 60
        except (OSError, ValueError, OverflowError):
            pass
    return seconds, 60 if row.get("minuteOnly") else 1


@dataclass
class Check:
    owner: tuple
    api: int
    original_size: int
    original_time: tuple
    local: tuple
    token: str = field(default_factory=lambda: secrets.token_hex(16))
    baseline: tuple | None = None
    target: tuple | None = None
    pending: tuple | None = None
    sending: tuple | None = None
    receipt: tuple | None = None
    confirm: tuple | None = None
    issue: str = ""
    inspect: bool = True
    due: float = 0
    missing_since: float | None = None
    hashing: tuple | None = None
    hashed: tuple | None = None
    changed_during_check: int = 0


class EditChecks(QObject):
    changed = Signal()
    issues = Property("QVariantList", lambda self: self._issues, notify=changed)

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._issues = []
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="file-edit")
        self._supported = 0

    def _entries(self):
        for path, entry in self.ui.watched_edits.items():
            if guard := entry.get("check"):
                yield Path(path), entry, guard

    def observe(self, state):
        self._supported = max(self._supported, version_api(state))

    def reset(self):
        self._supported = 0
        for _, _, g in self._entries():
            if g.hashing:
                g.hashing[1].cancel()

    def shutdown(self):
        self.reset()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _snapshot(self, minimum):
        ui = self.ui
        state = ui.paths.read_json("oplus-connectd-state.json", {})
        if not isinstance(state, dict):
            return ""
        device = state.get("device_id")
        if (not ui.multiDevice or not ui.connected or not ui.uploadReady or not ui.managementReady
                or not isinstance(device, str) or not device or device.casefold() != ui._active_device
                or state.get("connected") is not True or state.get("multi_device") is not True
                or type(ui._selection) is not int or type(state.get("selection")) is not int
                or state["selection"] != ui._selection or version_api(state) < minimum):
            return ""
        if ui.fileReady:
            if (state.get("file_ready") is not True or type(state.get("transfer_api")) is not int
                    or state["transfer_api"] != 1 or not ui.peer_file_ready(ui._active_device)):
                return ""
        elif not (independent_upload(state) and state.get("transport") == ui.transport
                  and ui.peer_upload_ready(ui._active_device)):
            return ""
        self.observe(state)
        return device

    def policy(self):
        if self.ui.multiDevice and not self._snapshot(self._supported):
            raise ValueError("无法核对手机文件服务，请刷新后重试")
        return self._supported

    def start(self, path, entry, mtime, policy):
        ui = self.ui
        if not policy:
            return
        remote = entry["remote_path"]
        if storage_path(remote) != remote or type(ui._selection) is not int:
            raise ValueError("编辑目标不属于当前设备")
        local = stamp(path)
        g = Check((ui._active_device, ui._selection), policy, local[-1], mtime or (0, 1), local)
        entry["check"] = g
        entry.update(size=local[-1], mtime_ns=local[-2], ctime_ns=local[2], sha256=self._digest(path, g, local))

    def _digest(self, path, g, local):
        if g.hashed and g.hashed[0] == local:
            return g.hashed[1]
        if g.hashing:
            previous, future = g.hashing
            if previous != local:
                future.cancel()
                g.hashing = None
            elif not future.done():
                return None
            else:
                g.hashing = None
                g.hashed = local, future.result()
                return g.hashed[1]
        if local[-1] >= 1024 * 1024:
            g.hashing = local, self._pool.submit(file_digest, path, local)
            return None
        g.hashed = local, file_digest(path, local)
        return g.hashed[1]

    def observing(self):
        return any(not g.issue for _, _, g in self._entries())

    def invalidate(self, folders):
        for _, entry, guard in self._entries():
            if (not guard.issue and not guard.sending and not guard.receipt
                    and str(PurePosixPath(entry["remote_path"]).parent) in folders):
                if not guard.inspect:
                    guard.due = max(guard.due, time.monotonic() + .6)
                    guard.inspect = True

    def refresh(self):
        rows = []
        for path, entry, g in self._entries():
            if not g.issue:
                continue
            try:
                modified = time.strftime("%Y/%m/%d %H:%M:%S", time.localtime(g.local[-2] // 10**9))
            except (ValueError, OverflowError, OSError):
                modified = ""
            rows.append(dict(id=g.token, name=entry["name"], remote=entry["remote_path"],
                             local=path.name, reason=g.issue, canReplace=g.target is not None,
                             localDate=modified, localSize=self.ui.format_size(g.local[-1]),
                             phoneDate=g.target[2] if g.target else "",
                             phoneSize=self.ui.format_size(g.target[0]) if g.target else ""))
        if self._issues != rows:
            self._issues = rows
            self.changed.emit()

    def _pause(self, g, message, target=None):
        g.issue = message
        g.target = target
        g.token = secrets.token_hex(16)
        g.pending = g.confirm = g.receipt = None
        g.changed_during_check = 0
        g.inspect = False
        self.ui._refresh_edit_summary()
        self.ui.toast.emit("文件回写已暂停，可在文件管理中核对两个版本")

    def _current(self, g):
        ui = self.ui
        return self._snapshot(g.api) if (ui._active_device, ui._selection) == g.owner else ""

    def _idle(self):
        return not self.ui.fileBusy and not any(
            j["device"] == self.ui._active_device and j["state"] in ACTIVE | {"queued"}
            for j in self.ui.transfer_queue.jobs)

    def tick(self):
        now = time.monotonic()
        available = 4 - sum(bool(g.pending) for _, _, g in self._entries())
        for path, entry, g in list(self._entries()):
            if g.issue or g.sending:
                continue
            if g.pending:
                if now >= g.pending[1]:
                    self._pause(g, "核对手机版本超时，未继续回写")
                continue
            try:
                current = stamp(path)
            except FileNotFoundError:
                # Atomic saves may briefly leave no directory entry.
                if g.missing_since is None:
                    g.missing_since = now
                if g.confirm or now - g.missing_since >= 3:
                    self._pause(g, "本机副本已移动或删除，未继续回写")
                continue
            except (OSError, ValueError):
                self._pause(g, "本机副本无法读取或已被替换")
                continue
            g.missing_since = None
            if g.local != current and not g.receipt:
                g.local = current
                g.due = now + (1.5 if not current[-1] else .6)
                if g.confirm:
                    self._pause(g, "确认后本机副本又有修改，请重新核对")
                continue
            if now < g.due or available <= 0:
                continue
            mode = "receipt" if g.receipt else "initial" if g.baseline is None and not g.confirm else "check"
            unchanged = (
                    current[-2], current[-1], current[2]) == (
                    entry["mtime_ns"], entry["size"], entry["ctime_ns"])
            if mode == "check" and not g.confirm and not g.inspect and unchanged and entry["sha256"]:
                continue
            device = self._current(g)
            if not device:
                self._pause(g, "设备或授权发生变化")
                continue
            if mode == "check" and not self._idle():
                continue
            digest = None
            if mode == "check":
                try:
                    digest = self._digest(path, g, current)
                except (OSError, ValueError):
                    self._pause(g, "读取本机副本失败或内容已变化，请重新核对")
                    continue
                if digest is None:
                    continue
                if unchanged and not entry["sha256"]:
                    entry["sha256"] = digest
                    if not g.inspect and not g.confirm:
                        continue
            try:
                req = management_request(device, "file.info.search", {"list": [entry["remote_path"]]})
            except ValueError:
                self._pause(g, "设备或授权发生变化")
                continue
            if not self.ui.write_file_request(req):
                self._pause(g, "手机文件通道不可用")
                continue
            g.pending = req["sessionId"], now + 12, mode, current, digest
            g.inspect = False
            available -= 1

    def handle(self, session, message):
        for path, entry, g in self._entries():
            if g.pending and session == g.pending[0]:
                break
        else:
            return False
        if (message.get("api") != "file.info.search"
                or str(message.get("deviceId", "")).casefold() != g.owner[0]):
            return True
        _, deadline, mode, local, digest = g.pending
        g.pending = None
        if not self._current(g) or time.monotonic() >= deadline:
            self._pause(g, "手机版本核对已失效")
            return True
        try:
            if str(message.get("statusCode")) not in ("0", "200"):
                raise ValueError()
            data = read_details(message, entry["remote_path"], False)
            if data["mtime"] < 315532800:
                raise ValueError()
            version = data["size"], int(data["mtime"]), data["modified"]
        except (TypeError, ValueError, OSError, OverflowError, RecursionError):
            self._pause(g, "手机原件已移动、删除或暂时无法核对")
            return True
        if mode == "initial":
            original, precision = g.original_time
            if version[0] != g.original_size or original and version[1] // precision != original // precision:
                self._pause(g, "下载期间手机原件发生了变化", version)
            else:
                g.baseline = version
            return True
        if mode == "receipt":
            if version[0] != g.receipt[-1]:
                self._pause(g, "手机收到的文件大小与本机提交的版本不符", version)
            else:
                g.baseline, g.receipt = version, None
                # A second save may have happened while the phone was
                # receiving the first. Never treat that as the accepted copy.
                if g.local != local:
                    g.local = local
                    g.due = time.monotonic() + (1.5 if not local[-1] else .6)
            return True
        expected = g.confirm[0] if g.confirm else g.baseline
        if expected[:2] != version[:2]:
            self._pause(g, "手机原件已更改，已保留两个版本", version)
            return True
        try:
            actual = stamp(path)
            if actual != local or (g.confirm and g.confirm[1] != actual) or g.inspect or not self._idle():
                if g.confirm:
                    self._pause(g, "确认后状态已变化，请重新核对")
                elif g.inspect:
                    g.changed_during_check += 1
                    if g.changed_during_check >= 3:
                        self._pause(g, "手机目录持续变化，稍后请重新核对")
                else:
                    g.inspect = True
                return True
            g.changed_during_check = 0
            if not g.confirm and digest == entry["sha256"]:
                self._record(entry, actual, digest)
                return True
            g.confirm = None
            def registered(ids):
                g.sending = ids[0], actual, digest
            binding = {}
            if g.api >= 2:
                dev, ino, ctime, mtime, size = actual
                binding = dict(selection=g.owner[1], dev=dev, ino=ino, size=size,
                               ctime=divmod(ctime, 10**9), mtime=divmod(mtime, 10**9))
            self.ui.transfer_queue.add("回写", [str(path)], entry["remote_path"], device=g.owner[0],
                                       edit_guard=binding, on_queued=registered)
        except (ValueError, OSError):
            self._pause(g, "未能提交已核对的文件")
        return True

    @staticmethod
    def _record(entry, local, digest):
        entry.update(size=local[-1], mtime_ns=local[-2], ctime_ns=local[2], sha256=digest)

    def finished(self, job):
        entry = self.ui.watched_edits.get(job["path"], {})
        g = entry.get("check")
        if (not g or not g.sending or g.sending[0] != job["id"]
                or job["device"] != g.owner[0] or job["target"] != entry["remote_path"]):
            return
        _, local, digest = g.sending
        g.sending = None
        if job["state"] != "done":
            self._pause(g, "本次回写没有完成，重新核对后才能继续")
            return
        self._record(entry, local, digest)
        g.receipt = local
        g.due = time.monotonic() + .6

    @Slot(str, str, result=bool)
    def resolve(self, token, action):
        for path, entry, g in self._entries():
            if g.issue and g.token == token:
                break
        else:
            return False
        ui = self.ui
        if action == "keep":
            if g.hashing:
                g.hashing[1].cancel()
            ui.watched_edits.pop(str(path))
            ui._refresh_edit_summary()
            return True
        if not self._current(g):
            return False
        try:
            if action == "download" and ui.fileReady:
                return ui.transfer_queue.add("下载", [entry["remote_path"]], device=g.owner[0])
            if action == "verify" and not ui.fileReady and ui.verifiedDownloadReady:
                return ui.transfer_queue.add("下载", [entry["remote_path"]], device=g.owner[0], verify_adb=True)
            if action == "replace" and g.target and self._idle():
                if stamp(path) != g.local:
                    self._pause(g, "本机副本已更改，请重新核对")
                    return False
                g.confirm = g.target, g.local
            elif action != "check":
                return False
            g.missing_since = None
            g.issue = ""
            g.target = None
            g.inspect = True
            g.due = 0
            ui._refresh_edit_summary()
            self.tick()
            return True
        except (ValueError, OSError):
            self._pause(g, "请检查本机副本和手机文件连接")
            return False

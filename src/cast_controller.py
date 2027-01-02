"""Phone-advertised cast apps and independently owned mirror windows."""
import base64
import contextlib
from http.client import HTTPConnection, HTTPException
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import unicodedata

from PySide6.QtCore import QObject, Property, Signal, Slot

from native_backend import PROJECT_ROOT, independent_upload
from cast_preferences import CastPreferences
from cast_drop import DropBridge
from cast_shortcuts import CastShortcuts
from phone_thumbnails import safe_image
from screen_request import restriction

CATALOG_LIMIT = 16 * 1024 * 1024
PACKAGE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z][a-zA-Z0-9_]*)+")
INSTANCE = re.compile("[0-9a-f]{16}")
AUDIO_STATUS = {
    "connecting": "正在连接此设备的调试音频通道…",
    "receiving": "正在接收电脑端音频，部分应用可能不允许采集",
    "failed": "未收到可用音频，请检查手机系统支持和电脑声音输出",
    "missing_device": "没有找到与当前手机匹配的已授权调试连接",
    "missing_server": "请先运行 python3 tools/prepare_cast_server.py 并重启客户端",
}


def valid_app(package):
    return isinstance(package, str) and len(package) <= 255 and PACKAGE.fullmatch(package)


def session(state):
    if state.get("connected") and isinstance(state.get("device_id"), str):
        return (state["device_id"].casefold(), state.get("selection"))


def endpoint(state):
    port = state.get("cast_app_port")
    if type(port) is not int or not 1024 <= port <= 65535 or not session(state):
        return None
    try:
        host = ipaddress.ip_address(state.get("peer"))
    except ValueError:
        return None
    if host.is_loopback and state.get("transport") != "usb" or host.is_unspecified or host.is_multicast:
        return None
    return str(host), port


def clean_name(info, package):
    try:
        name = base64.b64decode(info.get("name64", ""), validate=True).decode()
    except (ValueError, TypeError):
        name = ""
    original = name or info.get("name")
    if not isinstance(original, str):
        return package
    return "".join(c for c in original[:80] if not unicodedata.category(c).startswith("C")).strip() or package


def fetch_apps(host, port):
    # This endpoint is the Android app's local catalog. Ignore supplied IPs and
    # redirects, use only the current peer connection and the advertised port.
    with contextlib.closing(HTTPConnection(host, port, timeout=7)) as conn:
        conn.request("GET", "/data/all_white_app", headers={"Connection": "close"})
        response = conn.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise ValueError("bad response")
        raw = response.read(CATALOG_LIMIT + 1)
    if len(raw) > CATALOG_LIMIT:
        raise ValueError("catalog is too large")
    reply = json.loads(raw)
    if not isinstance(reply, dict) or str(reply.get("code")) != "200":
        raise ValueError("unavailable")
    payload = json.loads(reply["data"]) if isinstance(reply.get("data"), str) else reply.get("data")
    catalog = payload.get("all_white_app") if isinstance(payload, dict) else None
    if not isinstance(catalog, dict) or len(catalog) > 2048:
        raise ValueError("invalid app list")
    return {key: dict(package=key, name=clean_name(info, key), icon=safe_image(info.get("icon")))
            for key, info in catalog.items() if valid_app(key) and isinstance(info, dict)}


def valid_window(entry, epoch):
    return (isinstance(entry, dict) and entry.get("selection") == epoch
            and type(entry.get("cid")) is int and 0 <= entry["cid"] <= 255
            and type(entry.get("game")) is bool and isinstance(entry.get("instance"), str)
            and INSTANCE.fullmatch(entry["instance"]) and (entry.get("app") == "" or valid_app(entry.get("app"))))


def viewer_socket(paths, instance):
    return paths.runtime / f"view-{instance}.sock"


def server_available(paths):
    # The backend verifies the pinned digest again before invoking adb.
    path = Path(paths.environment().get("OPPO_SCRCPY_SERVER", "/usr/share/scrcpy/scrcpy-server"))
    return path.is_absolute() and path.is_file()


class CastController(QObject):
    changed = Signal()
    _received = Signal(object, object)

    def __init__(self, owner):
        super().__init__(owner)
        self.ui = owner
        self._options = CastPreferences(owner)
        self._drops = DropBridge(self)
        self._owner = self._endpoint = self._job = None
        self._catalog = None
        self._recent = []
        self._rows = []
        self._windows = []
        self._adb_both = False
        self._audio_status = ""
        self._waiting = {}
        self._unlock = self._unlock_request = None
        self._hint = ""
        self._shortcuts = CastShortcuts(self)
        self._received.connect(self._finish)

    apps = Property("QVariantList", lambda self: self._rows, notify=changed)
    options = Property(QObject, lambda self: self._options, constant=True)
    shortcuts = Property(QObject, lambda self: self._shortcuts, constant=True)
    hint = Property(str, lambda self: self._hint, notify=changed)
    busy = Property(bool, lambda self: self._job is not None, notify=changed)
    pending = Property(bool, lambda self: bool(self._waiting), notify=changed)
    windows = Property("QVariantList", lambda self: self._windows, notify=changed)
    game = Property(bool, lambda self: any(w["game"] for w in self._windows), notify=changed)
    mirror = Property(bool, lambda self: any(w["cid"] == 0 for w in self._windows), notify=changed)
    unlockAvailable = Property(bool, lambda self: self._unlock is not None, notify=changed)
    autoUnlock = Property(bool, lambda self: self._unlock == "auto", notify=changed)
    unlockPending = Property(bool, lambda self: self._unlock_request is not None, notify=changed)
    adbBoth = Property(bool, lambda self: self._adb_both, notify=changed)
    audioHint = Property(str, lambda self: self._audio_status, notify=changed)

    def clear(self):
        self._shortcuts.stop()
        self._drops.sync([])
        self._owner = self._endpoint = self._job = self._catalog = None
        self._recent, self._rows, self._windows = [], [], []
        self._waiting.clear()
        self._adb_both, self._audio_status = False, ""
        self._unlock = self._unlock_request = None
        self._hint = ""
        self.changed.emit()

    def _order(self):
        catalog = self._catalog or {}
        apps = list(catalog) if self._catalog is not None else self._recent
        rank = {key: i for i, key in enumerate(self._recent)}
        apps.sort(key=lambda k: (rank.get(k, len(rank)), catalog.get(k, {}).get("name", k).casefold()))
        self._rows = [dict(catalog.get(k, dict(name=k, package=k, icon="")), recent=k in rank) for k in apps]
        for window in self._windows:
            if window["app"]:
                window["name"] = catalog.get(window["app"], {}).get("name", window["app"])
        self.changed.emit()

    def sync(self, state, screen):
        key = session(state)
        if key != self._owner:
            self.clear()
            self._owner = key
            self._options.select(key[0] if key else "")
        if not key:
            return
        unlock = state.get("cast_unlock")
        if unlock not in ("auto", "every") or type(key[1]) is not int:
            unlock = None
        if self._unlock != unlock:
            self._unlock = unlock
            self._unlock_request = None
            self.changed.emit()
        elif self._unlock_request and time.monotonic() > self._unlock_request:
            self._unlock_request = None
            self.ui.toast.emit("未收到投屏设置更新，请检查设备连接后重试")
            self.changed.emit()
        address = endpoint(state)
        if address != self._endpoint:
            self._catalog = self._job = None
            self._endpoint = address
            self._hint = ""
            self._order()
        recent = state.get("recent_apps")
        recent = list(dict.fromkeys(k for k in recent if valid_app(k)))[:32] if isinstance(recent, list) else []
        if recent != self._recent:
            self._recent = recent
            self._order()
        windows = []
        for w in screen.get("windows") or []:
            if not valid_window(w, key[1]):
                continue
            label = "电竞投屏" if w["game"] else "手机投屏"
            if w["app"]:
                label = (self._catalog or {}).get(w["app"], {}).get("name", w["app"])
            windows.append(dict(w, name=label))
        windows.sort(key=lambda w: w["cid"])
        dirty = windows != self._windows
        self._windows = windows
        self._shortcuts.sync()
        can_send = state.get("file_ready") and state.get("transfer_api") == 1 or independent_upload(state)
        self._drops.sync(windows if can_send else [])
        status = screen.get("adb_audio") if windows else None
        hint = AUDIO_STATUS.get(status, "") if isinstance(status, str) else ""
        if hint != self._audio_status:
            self._audio_status = hint
            dirty = True
            if hint and status not in ("connecting", "receiving"):
                self.ui.toast.emit(hint)
        for w in windows:
            if self._waiting.pop(w["instance"], None):
                self._open(w)
                dirty = True
        for token, deadline in list(self._waiting.items()):
            if time.monotonic() > deadline:
                del self._waiting[token]
                dirty = True
                self.ui.toast.emit("投屏请求未建立，请检查设备或连接服务")
        if dirty:
            self.changed.emit()

    def _current(self):
        state = self.ui.paths.read_json("oplus-connectd-state.json", {})
        return state if self._owner and self._owner == session(state) else {}

    @Slot()
    def showFirst(self):
        if self._windows:
            self.show(self._windows[0]["instance"])

    def update_audio(self, mode):
        if mode != "both" and self._adb_both:
            self._adb_both = False
            self.changed.emit()
        if self._adb_both:
            state = self._current()
            if not state:
                return False
            return self.ui.command(f"audio both adb {state['selection']}")
        return self.ui.command(f"audio {mode}")

    @Slot(bool)
    def setAdbBoth(self, enabled):
        state = self._current()
        if (self.pending or self.ui.audioMode != "both" or type(state.get("selection")) is not int
                or state.get("transport") not in ("lan", "usb")):
            self.ui.toast.emit("设备或投屏状态已改变，请重新选择")
        elif enabled and not server_available(self.ui.paths):
            self.ui.toast.emit(AUDIO_STATUS["missing_server"])
        else:
            previous = self._adb_both
            self._adb_both = enabled
            if self._windows and not self.update_audio("both"):
                self._adb_both = previous
        self.changed.emit()

    @Slot(bool)
    def setAutoUnlock(self, enabled):
        state = self._current()
        if not self.unlockAvailable or state.get("cast_unlock") != self._unlock:
            self.ui.toast.emit("请先通过同账号认证连接这台手机")
        elif not self.unlockPending and self.autoUnlock != enabled:
            mode = "auto" if enabled else "every"
            if self.ui.command(f"cast_lock {state['selection']} {mode}"):
                self._unlock_request = time.monotonic() + 5
        self.changed.emit()

    @Slot()
    def refresh(self):
        if self.busy:
            return
        state = self._current()
        address = endpoint(state)
        if not address or address != self._endpoint:
            self._hint = "手机尚未发布应用列表" + ("，仅显示最近使用" if self._recent else "，请稍后刷新")
            self.changed.emit()
            return
        self._job = job = object()
        self._hint = "正在获取手机应用…"
        self.changed.emit()

        def run():
            try:
                items = fetch_apps(*address)
            except (HTTPException, OSError, KeyError, TypeError, ValueError, RecursionError):
                items = None
            try:
                self._received.emit(job, items)
            except RuntimeError:
                pass

        threading.Thread(target=run, daemon=True, name="cast-catalog").start()

    @Slot(object, object)
    def _finish(self, job, items):
        if job is not self._job:
            return
        self._job = None
        if endpoint(self._current()) != self._endpoint:
            self.clear()
            return
        if items is None:
            self._hint = "未能刷新，请检查手机互联服务"
        else:
            self._catalog = items
            self._hint = f"可投屏应用 {len(items)} 个"
        self._order()

    def _open(self, window, *, minimize=False):
        token = window["instance"]
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(.2)
                conn.connect(str(viewer_socket(self.ui.paths, token)))
                conn.sendall(b"hide\n" if minimize else b"show\n")
            return
        except OSError:
            if minimize:
                return
        try:
            subprocess.Popen([sys.executable, str(PROJECT_ROOT / "src/mirror_viewer.py"),
                              "--cid", str(window["cid"]), "--instance", token],
                             env=self.ui.paths.environment(), start_new_session=True)
        except OSError:
            self.ui.toast.emit("投屏查看窗口启动失败，可从投屏页重试")

    @Slot()
    def toggleAll(self):
        if not self._current() or not self._windows:
            return
        active = self.ui.paths.read_json("oplus-connectd-screen.json", {})
        if not isinstance(active, dict) or not isinstance(active.get("windows"), list):
            return
        live = {w["instance"] for w in active["windows"] if valid_window(w, self._owner[1])}
        current = [w for w in self._windows if w["instance"] in live]
        hide = any(self.ui.paths.read_json("view-state-" + w["instance"] + ".json", None) is True
                   for w in current)
        for window in current:
            self._open(window, minimize=hide)

    @Slot(str)
    def show(self, token):
        current = next((w for w in self._windows if w["instance"] == token), None)
        if current and self._current():
            self._open(current)

    @Slot(str)
    def stop(self, token):
        current = next((w for w in self._windows if w["instance"] == token), None)
        if current and self._current():
            self.ui.command(f"window {token} cast stop {current['cid']}")

    @Slot(str, bool)
    def start(self, package="", game=False, *, submit=None):
        state = self._current()
        if not self.ui.connected or not state:
            self.ui.toast.emit("设备已断开或切换，请重新选择")
            return
        existing = next((w for w in self._windows if w["app"] == package and w["game"] == game), None)
        if existing:
            self._open(existing)
            return
        if self.pending or self.ui.expandActive or self.ui.keyMouse.running or self.game or (game and self._windows):
            self.ui.toast.emit("请先结束冲突的投屏或屏幕协同")
            return
        if game and (package or state.get("transport") == "usb" and state.get("peer") == "127.0.0.1"):
            self.ui.toast.emit("电竞投屏需要手机原生投屏通道")
            return
        usb = state.get("transport") == "usb" and state.get("peer") == "127.0.0.1"
        if reason := restriction("game" if game else "phone", state.get("phone_switches"), usb):
            self.ui.toast.emit(reason)
            return
        if usb and not server_available(self.ui.paths):
            self.ui.toast.emit("USB 投屏需要先运行 python3 tools/prepare_cast_server.py")
            return
        if package and not any(a["package"] == package for a in self._rows):
            self.ui.toast.emit("手机应用列表已更改，请重新选择")
            return
        used = {w["cid"] for w in self._windows}
        cid = next((n for n in range(1, 256) if n not in used), None) if package else 0
        if cid is None or cid in used:
            self.ui.toast.emit("请先关闭一个投屏窗口")
            return
        token = secrets.token_hex(8)
        payload = dict(cid=cid, instance=token, selection=state.get("selection"), app=package, game=game,
                       audio=self.ui.audioMode, quality=self.ui.qualityMode, fps=self.ui.frameRate,
                       adb_both=submit is None and self._adb_both and self.ui.audioMode == "both")
        send = submit or self.ui.command
        if send("cast " + json.dumps(payload, separators=(",", ":"))):
            self._waiting[token] = time.monotonic() + 15
            self.changed.emit()
            self.ui.toast.emit("正在通过已授权的 USB 调试启动投屏" if usb else "已请求投屏，请在手机端确认")
            return True

"""User-initiated XiaoBu Next pairing. No external traffic before an explicit click.

The control socket only receives pairing status. It has no tunnel to local tools,
gateway credentials or files. A QR scan is not evidence of an authenticated peer.
"""
from __future__ import annotations

import asyncio
import base64
import ctypes
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import json
import logging
import re
import threading
import time
from urllib.parse import urlencode

from PySide6.QtCore import QBuffer, QIODevice, QObject, Property, QTimer, Signal, Slot
from PySide6.QtGui import QImage

from assistant_archive import new_id, scope
from assistant_models import ModelError, NEXT, TOKEN
from native_backend import PROJECT_ROOT, save_private_json


PAIR = "https://cpe-cloud-cn.heytapmobi.com/generic-agent/pair?"
UPLINK = "wss://crossplatform-api-cn.heytapmobi.com/pc-agent-wss?"
LIFETIME = 300
MAX_FRAME = 64 * 1024
PHONE = re.compile(r"[-A-Za-z0-9.:_]{4,160}")
BIND = ("bindSuccess", "bindGaSuccess", "gaBindSuccess", "BIND_SUCCESS")
UNBIND = ("unBind", "unbind", "gaUnBind", "UNBIND")
PC_KEYS = ("pcDeviceId", "pc_device_id", "gaDeviceId", "ga_device_id")
MOBILE_KEYS = ("mobileDeviceId", "mobile_device_id", "phoneDeviceId", "phone_device_id",
               "phoneGaDeviceId", "phone_ga_device_id")


@dataclass(frozen=True)
class AgentId:
    device: str = field(repr=False)
    account: str = field(repr=False)

    @property
    def pc(self):
        return self.device + self.account

    @property
    def uplink(self):
        return UPLINK + urlencode(dict(deviceId=self.pc, clientType="PC"))

    def qr(self, name, deadline_ms):
        data = dict(dvd=self.pc, acc=self.account, exp=str(deadline_ms))
        name = name.strip()
        if name and len(name.encode("utf-8")) <= 96 and name.isprintable():
            data["dvn"] = name
        # Match URLSearchParams in background module 70.
        return PAIR + urlencode(data, safe="*").replace("~", "%7E")


def identity(device, session):
    """17.100.15 devicespace: public agent address, distinct from the 3-byte discovery AD."""
    user = (session or {}).get("user")
    account = user.get("ssoId") if isinstance(user, dict) else None
    if (not isinstance(account, str) or not TOKEN.fullmatch(account) or len(account) > 256
            or session.get("countryCode") != "CN" or str(session.get("brand", "")).lower() != "heytap"):
        raise ModelError("手机配对需要当前中国大陆欢太账号")
    if not re.fullmatch("[0-9a-fA-F]{12}", device):
        raise ModelError("本机互联标识不可用，请先启动连接服务")
    return AgentId(device.lower(), hashlib.sha256(account.encode("utf-8")).hexdigest()[:8])


class _QR(ctypes.Structure):
    _fields_ = [("version", ctypes.c_int), ("width", ctypes.c_int), ("data", ctypes.POINTER(ctypes.c_ubyte))]


@lru_cache(maxsize=1)
def encoder():
    lib = ctypes.CDLL("libqrencode.so.4")
    lib.QRcode_encodeString8bit.argtypes = (ctypes.c_char_p, ctypes.c_int, ctypes.c_int)
    lib.QRcode_encodeString8bit.restype = ctypes.POINTER(_QR)
    lib.QRcode_free.argtypes = (ctypes.POINTER(_QR),)
    lib.QRcode_free.restype = None
    return lib


def qr_image(address):
    """Lossless black and white modules in memory, with the required quiet zone."""
    if len(address) > 512 or not address.startswith(PAIR) or "\x00" in address:
        raise ModelError("配对信息无效")
    lib = encoder()
    code = lib.QRcode_encodeString8bit(address.encode("ascii"), 0, 1)
    if not code:
        raise ModelError("生成配对码失败")
    try:
        width = code.contents.width
        if not 21 <= width <= 177:
            raise ModelError("生成配对码失败")
        grid = ctypes.string_at(code.contents.data, width * width)
    finally:
        lib.QRcode_free(code)
    size = width + 8
    pixels = bytearray([255]) * (size * size)
    for n, module in enumerate(grid):
        if module & 1:
            y, x = divmod(n, width)
            pixels[(y + 4) * size + 4 + x] = 0
    img = QImage(bytes(pixels), size, size, size, QImage.Format.Format_Grayscale8)
    out = QBuffer()
    out.open(QIODevice.OpenModeFlag.WriteOnly)
    if not img.save(out, "PNG"):
        raise ModelError("生成配对码失败")
    return "data:image/png;base64," + bytes(out.data().toBase64()).decode("ascii"), size


def mapping(value):
    if isinstance(value, str) and len(value) <= MAX_FRAME:
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def field_value(layers, names):
    values = set()
    for layer in layers:
        for name in names:
            if name in layer:
                value = layer[name]
                if not isinstance(value, str) or not PHONE.fullmatch(value):
                    return ""
                values.add(value.lower())
    return next(iter(values)) if len(values) == 1 else ""


def control(raw, pc):
    """Only accept explicit control events scoped to this PC, never tunnel data."""
    if not isinstance(raw, str) or not 0 < len(raw) <= MAX_FRAME:
        return None
    msg = mapping(raw)
    kind = msg.get("type")
    if kind is not None and (type(kind) is not int or kind != 1):
        return None
    body = mapping(msg.get("data"))
    if not body and kind == 1:
        data = msg.get("data")
        try:
            if isinstance(data, str):
                body = mapping(base64.b64decode(data, validate=True).decode("utf-8"))
            elif isinstance(data, list):
                body = mapping(bytes(data).decode("utf-8"))
        except (ValueError, UnicodeError, TypeError, OverflowError):
            return None
    cmd = msg.get("cmd") or body.get("cmd")
    if not isinstance(cmd, str) or cmd != body.get("cmd", cmd):
        return None
    layers = [msg, body, mapping(body.get("data"))]
    target = field_value(layers, PC_KEYS)
    if cmd.lower() == "connected":
        if any(k in v for v in layers for k in PC_KEYS) and target != pc:
            return None
        if any("deviceId" in v for v in layers) and field_value(layers, ("deviceId",)) != pc:
            return None
        return "ready", ""
    if target != pc or cmd not in BIND + UNBIND:
        return None
    if any(v.get("code", 0) not in (0, "0") or v.get("success", True) is not True for v in layers):
        return None
    phone = field_value(layers, MOBILE_KEYS)
    if not any(k in v for v in layers for k in MOBILE_KEYS):
        phone = field_value(layers, ("deviceId", "device_id"))
    if not phone or phone == pc:
        return None
    return ("bound" if cmd in BIND else "unbound"), phone


def _direct_connection(url, **options):
    try:
        from websockets.asyncio.client import connect
    except ImportError:
        import sys
        sys.path.insert(0, str(PROJECT_ROOT / "work/remote-python"))
        from websockets.asyncio.client import connect

    # The asyncio client normally follows HTTP redirects. The bearer must
    # only be transmitted to the original endpoint, including on a 307.
    class Direct(connect):
        def process_redirect(self, exc):
            return exc

    return Direct(url, **options)


def listen(address, token, stop, report):
    """One worker event loop owns TLS reads, writes and the opening handshake."""
    if stop.is_set():
        return
    asyncio.run(_listen_until_stopped(address, token, stop, report))


async def _listen_until_stopped(address, token, stop, report):
    # Closing the panel or changing account can happen during the handshake.
    if stop.is_set():
        return
    task = asyncio.create_task(_listen(address, token, stop, report))
    try:
        while not stop.is_set():
            done, _ = await asyncio.wait({task}, timeout=0.2)
            if done:
                return await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _listen(address, token, stop, report):
    log = logging.Logger("pair", level=logging.CRITICAL + 1)
    log.disabled = True
    async with _direct_connection(
            address.uplink, additional_headers={"Authorization": "Bearer " + token},
            compression=None, proxy=None, open_timeout=10, close_timeout=2, max_size=MAX_FRAME,
            max_queue=8, ping_interval=20, ping_timeout=15, logger=log) as ws:
        while not stop.is_set():
            raw = await ws.recv()
            if stop.is_set():
                return
            event = control(raw, address.pc)
            if event:
                report(*event)


class AssistantPair(QObject):
    changed = Signal()
    _event = Signal(str, str, str)

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._event.connect(self._handle)
        self._tick = QTimer(self)
        self._tick.setInterval(500)
        self._tick.timeout.connect(self._check)
        self._stop = None
        self._tag = self._qr = self._status = self._phone = ""
        self._address = self._owner = None
        self._expires = self._limit = self._remaining = self._modules = 0
        self._phase = "idle"
        self._shutdown = False

    active = Property(bool, lambda self: bool(self._tag), notify=changed)
    phase = Property(str, lambda self: self._phase, notify=changed)
    status = Property(str, lambda self: self._status, notify=changed)
    qr = Property(str, lambda self: self._qr, notify=changed)
    modules = Property(int, lambda self: self._modules, notify=changed)
    remaining = Property(int, lambda self: self._remaining, notify=changed)
    paired = Property(str, lambda self: ("…" + self._phone[-4:]) if self._phone else "", notify=changed)

    def _account(self):
        agent = self.ui.assistant
        session = self.ui.account_store.load_session()
        agent.check_account(session)
        if (not agent.allowed or agent.lane != NEXT or self.ui.account_store.is_expired(session)
                or not isinstance(session["token"], str) or not TOKEN.fullmatch(session["token"])):
            raise ModelError("请先在小布 Next 检查账号资格")
        return session

    def _local(self, session):
        try:
            path = self.ui.paths.config / "device-id.txt"
            device = path.read_text(encoding="ascii").strip() if path.stat().st_size < 128 else ""
        except (OSError, UnicodeError):
            device = ""
        return identity(device, session)

    def _cache(self, session):
        return self.ui.paths.config / "assistant" / scope(session) / "phone-pair.json"

    @Slot()
    def history(self):
        if self.active or self._shutdown:
            return
        self._phone = self._status = ""
        self._owner = None
        self._phase = "idle"
        try:
            session = self._account()
            address = self._local(session)
            self._owner = (scope(session), session["token"])
            path = self._cache(session)
            if path.stat().st_size <= 2048:
                data = mapping(path.read_text(encoding="utf-8"))
                phone = field_value([data], ("mobileDeviceId",))
                if phone and data.get("pcDeviceId") == address.pc and phone != address.pc:
                    self._phone = phone
        except ModelError as exc:
            self._status = str(exc)
        except (OSError, UnicodeError):
            pass
        self.changed.emit()

    @Slot()
    def start(self):
        if self._shutdown or self.active:
            return
        try:
            session = self._account()
            if self._owner is not None and self._owner != (scope(session), session["token"]):
                self.close()
                return
            address = self._local(session)
            encoder()
        except ModelError as exc:
            self._reset("error", str(exc))
            return
        except (AttributeError, OSError):
            self._reset("error", "请先安装 libqrencode.so.4")
            return
        self._owner = (scope(session), session["token"])
        self._address = address
        self._tag, self._stop = tag, stop = new_id(), threading.Event()
        self._phase, self._status = "connecting", "正在连接小布云…"
        self._limit = time.monotonic() + 15
        self._tick.start()
        self.changed.emit()

        def report(kind, phone=""):
            if not stop.is_set():
                try:
                    self._event.emit(tag, kind, phone)
                except RuntimeError:
                    pass

        def run():
            try:
                listen(address, session["token"], stop, report)
            except Exception:
                pass  # No sensitive transport exceptions in Qt logs.
            report("closed")
        threading.Thread(target=run, name="assistant-pair", daemon=True).start()

    def _valid(self):
        if self.active and not self._shutdown:
            try:
                session = self._account()
                if ((scope(session), session["token"]) == self._owner
                        and self._local(session) == self._address):
                    return session
            except ModelError:
                pass
            self.close()

    def check_account(self, session):
        if self._owner is not None and (self.ui.account_store.is_expired(session)
                or (scope(session), (session or {}).get("token")) != self._owner):
            self.close()

    def _check(self):
        if not self._valid():
            return
        if self._phase == "connecting":
            if time.monotonic() >= self._limit:
                self._reset("error", "云端未确认本机连接，请稍后重试")
            return
        remaining = min(self._limit - time.monotonic(), self._expires / 1000 - time.time())
        if remaining <= 0:
            self._reset("expired", "二维码已过期，请刷新")
        elif int(remaining + 0.999) != self._remaining:
            self._remaining = int(remaining + 0.999)
            self.changed.emit()

    def _handle(self, tag, event, phone):
        if tag != self._tag or not tag or not (session := self._valid()):
            return
        self._check()
        if not self.active:
            return
        if event == "ready" and self._phase == "connecting":
            self._expires = int(time.time() * 1000) + 1000 * LIFETIME
            self._limit = time.monotonic() + LIFETIME
            try:
                raw = self._address.qr(self.ui.computerName, self._expires)
                self._qr, self._modules = qr_image(raw)
            except (ModelError, UnicodeError, AttributeError, OSError):
                self._reset("error", "无法生成配对码")
                return
            self._phase, self._status, self._remaining = "scan", "请使用手机上的小布 Next 扫码", LIFETIME
            self.changed.emit()
        elif event == "bound" and self._phase == "scan" and PHONE.fullmatch(phone):
            path = self._cache(session)
            self._phone = phone
            notice = "小布云已确认绑定。聊天和工具权限需另行配置。"
            try:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                save_private_json(path, dict(pcDeviceId=self._address.pc, mobileDeviceId=phone,
                                             confirmedAt=int(time.time())))
            except OSError:
                notice = "云端已确认绑定，本机未能保存记录"
            self._reset("bound", notice)
        elif event == "unbound" and self._phone and phone == self._phone:
            self._forget(session)
            self._reset("idle", "手机已解除绑定")
        elif event == "closed":
            self._reset("error", "小布云连接中断，请核对网络、账号和服务资格")

    def _forget(self, session):
        try:
            self._cache(session).unlink(missing_ok=True)
            self._phone = ""
        except OSError:
            self._status = "无法移除本机记录"

    @Slot()
    def forget(self):
        if self.active or self._shutdown:
            return
        try:
            current = self._account()
            if not self._phone or self._owner != (scope(current), current["token"]):
                self.close()
                return
            self._forget(current)
            if not self._phone:
                self._phase, self._status = "idle", "已移除本机记录。云端解绑需在手机完成。"
        except ModelError as exc:
            self._status = str(exc)
        self.changed.emit()

    def _reset(self, phase, text):
        if self._stop is not None:
            self._stop.set()
        self._tick.stop()
        self._tag = self._qr = ""
        if not self._phone:
            self._owner = None
        self._address = self._stop = None
        self._phase, self._status = phase, text
        self._remaining = self._modules = self._limit = self._expires = 0
        self.changed.emit()

    @Slot()
    def close(self):
        self._phone = ""
        self._reset("idle", "")

    def shutdown(self):
        self._shutdown = True
        self.close()

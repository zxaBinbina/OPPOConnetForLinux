"""Optional, per-session Wayland InputCapture helper.

Only a portal-provided libei receiver is used. There is no evdev access,
global keyboard hook, persistent permission or raw input recording. The helper
owns the portal session, so losing the desktop pipe releases the compositor.
"""
import ctypes as ct
from dataclasses import dataclass
import json
import math
import os
import secrets
import sys

from key_mouse_keys import EV_TO_VK

PORTAL = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
CAPTURE = "org.freedesktop.portal.InputCapture"
REQUEST = "org.freedesktop.portal.Request"
SESSION = "org.freedesktop.portal.Session"


@dataclass(frozen=True)
class Edge:
    side: int
    segment: tuple
    bounds: tuple

    def fraction(self, position):
        if not position:
            return .5
        width, height, x, y = self.bounds
        value = (position[1] - y) / height if self.side < 2 else (position[0] - x) / width
        return min(1., max(0., value))

    def inside(self, fraction):
        width, height, x, y = self.bounds
        if self.side < 2:
            return float(x + (width - 8 if self.side == 0 else 8)), y + (height - 1) * fraction
        return x + (width - 1) * fraction, float(y + (8 if self.side == 2 else height - 8))


def barriers(raw, side):
    """Emit only the exposed, inclusive pixel runs of each display edge."""
    if not 0 <= side <= 4 or not 1 <= len(raw) <= 64:
        raise ValueError("invalid desktop geometry")
    zones = [tuple(region) for region in raw]
    if any(not (32 <= w <= 65535 and 32 <= h <= 65535) for w, h, x, y in zones):
        raise ValueError("invalid desktop size")
    result = {}
    seen = set()
    for bounds in zones:
        w, h, x, y = bounds
        for direction in ((0, 1) if side == 4 else (side,)):
            vertical = direction < 2
            origin = (x + w, x, y, y + h)[direction]
            sample = origin - int(direction in (1, 2))
            parts = [(y, y + h)] if vertical else [(x, x + w)]
            for other in zones:
                a, b, i, j = other
                low, high, start, end = (i, i + a, j, j + b) if vertical else (j, j + b, i, i + a)
                if not low <= sample < high:
                    continue
                remaining = []
                for lo, hi in parts:
                    if start > lo:
                        remaining.append((lo, min(start, hi)))
                    if end < hi:
                        remaining.append((max(end, lo), hi))
                parts = remaining
            for start, end in parts:
                segment = (origin, start, origin, end - 1) if vertical else (start, origin, end - 1, origin)
                if segment not in seen and end - start >= 2:
                    seen.add(segment)
                    result[len(result) + 1] = Edge(direction, segment, bounds)
    if not result:
        raise ValueError("no outer edge")
    return result


def emit(action, **values):
    frame = (json.dumps(dict(action=action, **values), separators=(",", ":"), allow_nan=False) + "\n").encode()
    if os.write(1, frame) != len(frame):
        raise BrokenPipeError()


class Receiver:
    """Small binding to the stable libei.so.1 *receiver* API only."""
    def __init__(self, fd):
        self.lib = ct.CDLL("libei.so.1")
        self._devices = {}
        self._capabilities = {}
        self._scroll = {}
        self.activation = None
        self._bind()
        self.ctx = self.lib.ei_new_receiver(None)
        if not self.ctx:
            os.close(fd)
            raise OSError("libei initialization failed")
        self.lib.ei_configure_name(self.ctx, b"OPPO Connect for Linux")
        # libei takes ownership of this socket on setup.
        if self.lib.ei_setup_backend_fd(self.ctx, fd) != 0:
            self.close()
            raise OSError("cannot establish EIS receiver")
        self.fd = self.lib.ei_get_fd(self.ctx)

    def _bind(self):
        ptr, num = ct.c_void_p, ct.c_int
        def define(name, result, *args):
            fn = getattr(self.lib, "ei_" + name)
            fn.argtypes = list(args)
            fn.restype = result
        for name in ("new_receiver", "get_event", "event_get_seat", "event_get_device", "event_unref", "unref"):
            define(name, ptr, ptr)
        for name in ("dispatch", "seat_bind_capabilities"):
            define(name, None, ptr)
        define("configure_name", None, ptr, ct.c_char_p)
        define("setup_backend_fd", num, ptr, num)
        define("device_has_capability", ct.c_bool, ptr, num)
        for name in ("get_fd", "event_get_type", "event_scroll_get_discrete_dx", "event_scroll_get_discrete_dy"):
            define(name, num, ptr)
        for name in ("emulating_get_sequence", "keyboard_get_key", "button_get_button"):
            define("event_" + name, ct.c_uint32, ptr)
        for name in ("keyboard_get_key_is_press", "button_get_is_press"):
            define("event_" + name, ct.c_bool, ptr)
        for kind in ("scroll", "pointer"):
            for axis in ("dx", "dy"):
                define(f"event_{kind}_get_{axis}", ct.c_double, ptr)

    def close(self):
        if self.ctx:
            self.lib.ei_unref(self.ctx)
            self.ctx = None

    def dispatch(self, handle):
        lib = self.lib
        lib.ei_dispatch(self.ctx)
        while event := lib.ei_get_event(self.ctx):
            try:
                self._consume(lib.ei_event_get_type(event), event, handle)
            finally:
                lib.ei_event_unref(event)

    def _consume(self, kind, event, handle):
        lib = self.lib
        if kind == 2:  # DISCONNECT
            raise ConnectionError()
        if kind == 3:  # SEAT_ADDED: pointer, keyboard, scroll and buttons
            lib.ei_seat_bind_capabilities(lib.ei_event_get_seat(event), 1, 4, 16, 32, ct.c_void_p())
            return
        if kind not in (5, 6, 7, 100, 200, 201, 300, 500, 600, 603, 700):
            return
        device = lib.ei_event_get_device(event)
        if kind == 5:
            self._capabilities[device] = {cap for cap in (1, 4, 32) if lib.ei_device_has_capability(device, cap)}
            return
        if kind == 6:
            self._capabilities.pop(device, None)
        if kind == 200:
            self._devices[device] = lib.ei_event_emulating_get_sequence(event)
            return
        if kind in (6, 7, 201):
            seq = self._devices.pop(device, None)
            self._scroll.pop(device, None)
            if self.activation is not None and seq == self.activation:
                handle("leave")
            return
        # Portal and EIS ordering is not guaranteed. Never deliver events
        # from an earlier activation (including held modifiers).
        if self.activation is None or self._devices.get(device) != self.activation:
            return
        if kind == 300:
            dx, dy = lib.ei_event_pointer_get_dx(event), lib.ei_event_pointer_get_dy(event)
            if math.isfinite(dx) and math.isfinite(dy):
                handle("motion", x=dx, y=dy)
        elif kind == 500:
            button = lib.ei_event_button_get_button(event) - 0x110
            if 0 <= button <= 2:
                handle("button", button=button, down=lib.ei_event_button_get_is_press(event))
        elif kind == 700:
            code = lib.ei_event_keyboard_get_key(event)
            pressed = lib.ei_event_keyboard_get_key_is_press(event)
            if code == 88:
                if pressed:
                    handle("leave")
            elif code in EV_TO_VK:
                handle("key", vk=EV_TO_VK[code], down=pressed)
        elif kind == 600:
            # Events may carry both smooth and v120 scroll in one frame.
            self._scroll.setdefault(device, (round(lib.ei_event_scroll_get_dx(event) * 12),
                                             -round(lib.ei_event_scroll_get_dy(event) * 12)))
        elif kind == 603:
            self._scroll[device] = (lib.ei_event_scroll_get_discrete_dx(event),
                                    -lib.ei_event_scroll_get_discrete_dy(event))
        elif kind == 100 and device in self._scroll:
            x, y = self._scroll.pop(device)
            if x or y:
                handle("scroll", x=x, y=y)

    def select(self, activation_id):
        self.activation = activation_id
        self._scroll.clear()

    @property
    def ready(self):
        # A working keyboard is necessary for the local F12 escape.
        return {1, 4, 32} <= set().union(*self._capabilities.values())


class Portal:
    def __init__(self, side):
        from gi.repository import Gio, GLib
        self.gio, self.glib = Gio, GLib
        self.var = GLib.Variant
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        self.loop = GLib.MainLoop()
        self.side = side
        self.session = self.receiver = self.active = None
        self.pending = {}
        self.edges = {}
        self._input = bytearray()
        self._stopped = False
        self._enabled = False
        for interface, signal in ((REQUEST, "Response"), (SESSION, "Closed"), (CAPTURE, None)):
            self.bus.signal_subscribe(PORTAL, interface, signal, None, None,
                                      Gio.DBusSignalFlags.NONE, self.signal)
        self.bus.connect("closed", lambda *_: self.finish())

    def _call(self, method, arguments, *, interface=CAPTURE, path=PATH):
        return self.bus.call_sync(PORTAL, path, interface, method, arguments, None,
                                  self.gio.DBusCallFlags.NONE, 2500, None).unpack()

    def _request(self, method, signature, arguments, options, callback, extra=()):
        token = "kms" + secrets.token_hex(10)
        options["handle_token"] = self.var("s", token)
        params = self.var(signature, (*arguments, options, *extra))
        path, = self._call(method, params)
        self.pending[path] = callback

    def start(self):
        token = self.var("s", "oppo" + secrets.token_hex(10))
        caps = {"capabilities": self.var("u", 3)}
        version, = self._call("Get", self.var("(ss)", (CAPTURE, "version")),
                              interface="org.freedesktop.DBus.Properties")
        if version >= 2:
            result, = self._call("CreateSession2", self.var("(a{sv})", ({"session_handle_token": token},)))
            self.session = result["session_handle"]
            self._request("Start", "(osa{sv})", (self.session, ""), caps, self._started)
        else:
            self._request("CreateSession", "(sa{sv})", ("",), dict(caps, session_handle_token=token), self._started)

    def _started(self, result):
        if not self.session:
            self.session = result["session_handle"]
        if result["capabilities"] & 3 != 3:
            raise PermissionError()
        self._request("GetZones", "(oa{sv})", (self.session,), {}, self._zones)

    def _zones(self, result):
        self.edges = barriers(result["zones"], self.side)
        params = [{"barrier_id": self.var("u", number), "position": self.var("(iiii)", edge.segment)}
                  for number, edge in self.edges.items()]
        self._request("SetPointerBarriers", "(oa{sv}aa{sv}u)", (self.session,), {}, self._enable,
                      (params, result["zone_set"]))

    def _enable(self, result):
        if result.get("failed_barriers"):
            raise PermissionError()
        args = self.var("(oa{sv})", (self.session, {}))
        if not self.receiver:
            reply, fds = self.bus.call_with_unix_fd_list_sync(
                PORTAL, PATH, CAPTURE, "ConnectToEIS", args, None, self.gio.DBusCallFlags.NONE, 2500, None)
            self.receiver = Receiver(fds.get(reply.unpack()[0]))
            self.watch(self.receiver.fd, self._events)
            # Do not install an active input barrier on an unusable EIS link.
            self.glib.timeout_add_seconds(5, self._check_devices)
        self._enable_when_ready()

    def _check_devices(self):
        if not self.receiver.ready:
            self.finish()
        return False

    def _enable_when_ready(self):
        if self._enabled or self.pending or not self.receiver.ready:
            return
        args = self.var("(oa{sv})", (self.session, {}))
        self._call("Enable", args)
        self._enabled = True
        emit("ready")

    def signal(self, bus, sender, path, interface, signal, args):
        try:
            if self._stopped:
                return
            if interface == REQUEST:
                if callback := self.pending.pop(path, None):
                    code, reply = args.unpack()
                    if code:
                        self.finish()
                    else:
                        callback(reply)
            elif interface == SESSION and path == self.session:
                self.finish()
            elif interface == CAPTURE:
                session, info = args.unpack()
                if session == self.session:
                    self._capture(signal, info)
        except Exception:
            self.finish()

    def _capture(self, signal, info):
        if signal == "Activated":
            if self.active or not self.receiver:
                self.finish()
                return
            activation = info["activation_id"]
            edge = self.edges.get(info.get("barrier_id"))
            if not edge:
                self.release(activation)
                return
            fraction = edge.fraction(info.get("cursor_position"))
            self.active = (activation, edge, fraction)
            self.receiver.select(activation)
            emit("enter", side=edge.side, fraction=fraction, activation=activation)
        elif signal == "Deactivated":
            if self.active and info.get("activation_id") == self.active[0]:
                self._leave(release=False)
        elif signal == "Disabled":
            self.finish()
        elif signal == "ZonesChanged":
            self._enabled = False
            self._leave()
            if self.pending:
                self.finish()
            else:
                self._request("GetZones", "(oa{sv})", (self.session,), {}, self._zones)

    def release(self, activation, position=None):
        options = {"activation_id": self.var("u", activation)}
        if position:
            options["cursor_position"] = self.var("(dd)", position)
        self._call("Release", self.var("(oa{sv})", (self.session, options)))

    def _leave(self, fraction=None, *, release=True):
        if self.active:
            activation, edge, start = self.active
            self.active = None
            self.receiver.select(None)
            if release:
                self.release(activation, edge.inside(fraction if fraction is not None else start))
            emit("leave", activation=activation)

    def _events(self):
        def forward(action, **data):
            if self.active:
                if action == "leave":
                    self._leave()
                else:
                    emit(action, activation=self.active[0], **data)
        self.receiver.dispatch(forward)
        if self._enabled and not self.receiver.ready:
            self.finish()
        else:
            self._enable_when_ready()

    def _control(self):
        chunk = os.read(0, 4096)
        if not chunk:
            self.finish()
            return
        self._input.extend(chunk)
        while b"\n" in self._input:
            line, _, self._input = self._input.partition(b"\n")
            command, number, position = line.split()
            if command == b"return" and self.active and int(number) == self.active[0]:
                fraction = float(position)
                if 0 <= fraction <= 1:
                    self._leave(fraction)
        if len(self._input) > 1024:
            self.finish()

    def watch(self, fd, callback):
        glib = self.glib
        def ready(fd, condition, *_):
            try:
                if condition & (glib.IO_ERR | glib.IO_HUP):
                    self.finish()
                else:
                    callback()
            except Exception:
                self.finish()
            return not self._stopped
        glib.io_add_watch(fd, glib.PRIORITY_DEFAULT, glib.IO_IN | glib.IO_ERR | glib.IO_HUP, ready)

    def finish(self):
        self._stopped = True
        self.loop.quit()

    def run(self):
        try:
            self.watch(0, self._control)
            self.start()
            self.loop.run()
        finally:
            if self.receiver:
                self.receiver.close()
            if self.session:
                self._call("Close", None, interface=SESSION, path=self.session)


if __name__ == "__main__":
    try:
        # A blocked or closed UI must never leave the desktop captured.
        os.set_blocking(1, False)
        Portal(int(sys.argv[1])).run()
    except Exception:
        # Qt reports failure and retains the window-only path. Never send
        # exception details (which may contain input data) over stderr.
        sys.exit(1)

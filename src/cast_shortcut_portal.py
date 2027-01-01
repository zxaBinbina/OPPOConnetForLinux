"""One foreground casting session, one user-approved visibility shortcut.

Portal permission and registration end with this helper's D-Bus connection.
Neither window control nor input injection is available on this connection.
"""
import json
import os
import re
import secrets
import sys

PORTAL = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
KEYS = "org.freedesktop.portal.GlobalShortcuts"
REQUEST = "org.freedesktop.portal.Request"
SESSION = "org.freedesktop.portal.Session"
ID = "oppo-show-cast"


def trigger(sequence):
    if not re.fullmatch(r"(?:Ctrl\+Alt|Alt\+Shift|Alt)\+(?:[A-Z0-9=-]|F(?:[1-9]|1[0-2]))", sequence):
        raise ValueError()
    parts = sequence.split("+")
    key = parts[-1]
    name = {"-": "minus", "=": "equal"}.get(key, key if len(key) > 1 else key.lower())
    return "+".join([s.upper() for s in parts[:-1]] + [name])


def emit(**data):
    print(json.dumps(data), flush=True)


class Portal:
    def __init__(self, sequence):
        from gi.repository import GLib, Gio
        self.var = GLib.Variant
        self.loop, self.glib, self.gio = GLib.MainLoop(), GLib, Gio
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        self.sequence = trigger(sequence)
        self.session = self.pending = None
        self.ready = False
        for interface, name in ((REQUEST, "Response"), (SESSION, "Closed"), (KEYS, "Activated"),
                                (KEYS, "ShortcutsChanged")):
            self.bus.signal_subscribe(PORTAL, interface, name, None, None,
                                      Gio.DBusSignalFlags.NONE, self.signal)
        self.bus.connect("closed", lambda *_: self.loop.quit())
        self.bus.signal_subscribe("org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
                                  "/org/freedesktop/DBus", PORTAL, Gio.DBusSignalFlags.NONE, self.owner_changed)

    def owner_changed(self, bus, sender, path, interface, name, values):
        if values.unpack()[1]:
            self.loop.quit()

    def call(self, interface, method, params=None, path=PATH):
        return self.bus.call_sync(PORTAL, path, interface, method, params, None,
                                  self.gio.DBusCallFlags.NONE, 3000, None).unpack()

    def request(self, method, signature, *args, **options):
        options["handle_token"] = self.var("s", "cast" + secrets.token_hex(10))
        self.pending, = self.call(KEYS, method, self.var(signature, (*args, options)))

    def start(self):
        self.request("CreateSession", "(a{sv})",
                     session_handle_token=self.var("s", "oppo" + secrets.token_hex(10)))

    def bind(self, session):
        if not isinstance(session, str) or not session.startswith(PATH + "/session/"):
            raise ValueError()
        self.session = session
        shortcut = (ID, {"description": self.var("s", "显示或隐藏所有 OPPO 互联投屏窗口"),
                         "preferred_trigger": self.var("s", self.sequence)})
        self.request("BindShortcuts", "(oa(sa{sv})sa{sv})", session, [shortcut], "")

    def changed(self, shortcuts):
        label = next((opts.get("trigger_description") for key, opts in shortcuts if key == ID), None)
        if not isinstance(label, str) or not label.strip() or len(label) > 96 or not label.isprintable():
            raise ValueError()
        self.ready = True
        emit(bound=label)

    def signal(self, bus, sender, path, interface, name, payload):
        try:
            args = payload.unpack()
            if interface == REQUEST and name == "Response" and path == self.pending:
                self.pending = None
                code, result = args
                if code != 0:
                    return self.loop.quit()
                if self.session is None:
                    self.bind(result["session_handle"])
                else:
                    self.changed(result["shortcuts"])
            elif interface == SESSION and path == self.session and name == "Closed":
                self.loop.quit()
            elif interface == KEYS and path == PATH and self.ready and args[0] == self.session:
                if name == "Activated" and args[1] == ID:
                    emit(toggle=True)
                elif name == "ShortcutsChanged":
                    self.changed(args[1])
        except Exception:
            self.loop.quit()

    def run(self):
        glib = self.glib
        glib.io_add_watch(0, glib.PRIORITY_DEFAULT, glib.IO_IN | glib.IO_HUP | glib.IO_ERR,
                          lambda *_: self.loop.quit() or False)
        try:
            self.start()
            self.loop.run()
        finally:
            if self.pending:
                self.call(REQUEST, "Close", path=self.pending)
            if self.session:
                self.call(SESSION, "Close", path=self.session)


if __name__ == "__main__":
    try:
        os.set_blocking(1, False)
        Portal(sys.argv[1]).run()
    except Exception:
        sys.exit(1)

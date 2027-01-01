"""Exercise global shortcuts on a private bus. Never ask the user's portal."""
import importlib.util
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import time
import unittest
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from cast_shortcut_portal import PORTAL, SESSION, REQUEST, KEYS, PATH, ID, trigger

XML = Path("/usr/share/dbus-1/interfaces") / (KEYS + ".xml")


class TriggerTest(unittest.TestCase):
    def test_only_shortcuts_supported_by_preferences(self):
        for sequence, expected in [("Ctrl+Alt+R", "CTRL+ALT+r"), ("Alt+Shift+F9", "ALT+SHIFT+F9"),
                                   ("Alt+-", "ALT+minus"), ("Alt+=", "ALT+equal")]:
            self.assertEqual(trigger(sequence), expected)
        for sequence in ("", "W", "F12", "Ctrl+F", "Alt+F13", "Alt+W\n", "Alt+F1+Home"):
            with self.assertRaises(ValueError):
                trigger(sequence)


@unittest.skipUnless(shutil.which("dbus-daemon") and importlib.util.find_spec("gi") and XML.exists(),
                     "requires portal introspection and a private D-Bus daemon")
class PrivatePortalTest(unittest.TestCase):
    def setUp(self):
        from gi.repository import Gio, GLib
        self.enterContext(warnings.catch_warnings())
        warnings.filterwarnings("ignore", category=DeprecationWarning, module="gi.events")
        v = self.v = GLib.Variant
        self.context = GLib.MainContext.default()
        daemon = self.enterContext(subprocess.Popen(
            ["dbus-daemon", "--session", "--nofork", "--print-address=1"], stdout=subprocess.PIPE, text=True))
        self.addCleanup(daemon.terminate)
        self.address = daemon.stdout.readline().strip()
        self.assertTrue(self.address.startswith("unix:"))
        flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        bus = self.bus = Gio.DBusConnection.new_for_address_sync(self.address, flags, None, None)
        self.addCleanup(bus.close_sync, None)
        dbus = "org.freedesktop.DBus"
        self.assertEqual(bus.call_sync(dbus, "/org/freedesktop/DBus", dbus, "RequestName",
            v("(su)", (PORTAL, 0)), None, 0, 1000, None).unpack(), (1,))
        self.session = PATH + "/session/cast/test"
        self.calls = []
        self.labels = [(ID, {"trigger_description": v("s", "Ctrl+Alt+X")})]
        self.status = 0

        def serve(conn, sender, path, iface, method, params, invocation):
            self.calls.append((method, params.unpack()))
            if method == "Close":
                invocation.return_value(None)
                return
            handle = PATH + "/request/test/" + params.unpack()[-1]["handle_token"]
            invocation.return_value(v("(o)", (handle,)))
            if method == "CreateSession":
                result = dict(session_handle=v("s", self.session))
                code = 0
            else:
                result = dict(shortcuts=v("a(sa{sv})", self.labels))
                code = self.status
            conn.emit_signal(sender, handle, REQUEST, "Response", v("(ua{sv})", (code, result)))

        interface = Gio.DBusNodeInfo.new_for_xml(XML.read_text()).lookup_interface(KEYS)
        bus.register_object(PATH, interface, serve, lambda *_: v("u", 2), None)
        close = Gio.DBusNodeInfo.new_for_xml(f'<node><interface name="{SESSION}">'
                                            '<method name="Close"/></interface></node>')
        bus.register_object(self.session, close.interfaces[0], serve, None, None)

    def start(self):
        child = self.enterContext(subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "src/cast_shortcut_portal.py"), "Alt+W"],
            env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS=self.address), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0))
        self.addCleanup(child.kill)
        self.addCleanup(child.stdin.close)
        self.child = child

    def receive(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            while self.context.pending():
                self.context.iteration(False)
            if select.select([self.child.stdout], [], [], .01)[0]:
                raw = self.child.stdout.readline()
                return json.loads(raw) if raw else None
        self.fail(f"Private portal timeout {self.calls}")

    def closed(self):
        self.assertIsNone(self.receive())
        self.assertEqual(self.child.wait(2), 0, self.child.stderr.read())
        self.assertEqual([k for k, _ in self.calls], ["CreateSession", "BindShortcuts", "Close"])

    def test_only_assigned_key_and_current_session_reach_client(self):
        self.start()
        self.assertEqual(self.receive(), dict(bound="Ctrl+Alt+X"))
        session, shortcuts, parent, opts = self.calls[-1][1]
        self.assertEqual((session, parent), (self.session, ""))
        self.assertEqual([(k, d["preferred_trigger"]) for k, d in shortcuts], [(ID, "ALT+w")])
        for path, key in [(session + "/other", ID), (session, "other")]:
            self.bus.emit_signal(None, PATH, KEYS, "Activated", self.v("(osta{sv})", (path, key, 0, {})))
        changed = [(ID, dict(trigger_description=self.v("s", "Alt+Z")))]
        self.bus.emit_signal(None, PATH, KEYS, "ShortcutsChanged", self.v("(oa(sa{sv}))", (session, changed)))
        self.assertEqual(self.receive(), dict(bound="Alt+Z"))
        self.bus.emit_signal(None, PATH, KEYS, "Activated", self.v("(osta{sv})", (session, ID, 0, {})))
        self.assertEqual(self.receive(), dict(toggle=True))
        self.bus.emit_signal(None, PATH, KEYS, "ShortcutsChanged", self.v("(oa(sa{sv}))", (session, [])))
        self.closed()

    def test_declined(self):
        self.status = 1
        self.start()
        self.closed()

    def test_no_shortcut_assigned(self):
        self.labels = []
        self.start()
        self.closed()

    def test_stdin_eof_ends_session(self):
        self.start()
        self.assertEqual(self.receive(), dict(bound="Ctrl+Alt+X"))
        self.child.stdin.close()
        self.closed()

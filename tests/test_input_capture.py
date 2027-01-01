"""No system portal or actual input device is used by these tests."""
import ctypes as ct
import ctypes.util
import importlib.util
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from input_capture import Portal, Receiver, barriers, CAPTURE, REQUEST, SESSION, PORTAL, PATH
from key_mouse_keys import EV_TO_VK


class Geometry(unittest.TestCase):
    def test_up_down_right_left_return_inward_and_bound_fraction(self):
        screen = [(1920, 1080, 0, 0)]
        for direction, segment in enumerate(((1920, 0, 1920, 1079), (0, 0, 0, 1079),
                                             (0, 0, 1919, 0), (0, 1080, 1919, 1080))):
            edge = barriers(screen, direction)[1]
            self.assertEqual(edge.segment, segment)
            self.assertEqual(edge.fraction((960., 540.)), .5)
            self.assertEqual(edge.fraction((-100., -10.)), 0)
            self.assertEqual(edge.fraction((2000., 1500.)), 1)
            x, y = edge.inside(.5)
            self.assertTrue(0 < x < 1920 and 0 < y < 1080)
        self.assertEqual(len(barriers(screen, 4)), 2)
        for bad in ([], [(0, 0, 0, 0)], [(-1, 1090, 0, 0)]):
            with self.assertRaises(ValueError):
                barriers(bad, 0)

    def test_internal_seams_are_never_barriers(self):
        screen = [(1920, 1080, -1920, 0), (1200, 720, 0, 75)]
        self.assertEqual([e.segment for e in barriers(screen, 0).values()],
                         [(0, 0, 0, 74), (0, 795, 0, 1079), (1200, 75, 1200, 794)])
        self.assertEqual([e.segment for e in barriers(screen, 1).values()], [(-1920, 0, -1920, 1079)])
        vertical = [(1280, 720, 0, -720), (1280, 720, 0, 0)]
        self.assertEqual([e.segment for e in barriers(vertical, 2).values()], [(0, -720, 1279, -720)])
        self.assertEqual([e.segment for e in barriers(vertical, 3).values()], [(0, 720, 1279, 720)])

    def test_physical_virtual_key_mapping(self):
        self.assertEqual([EV_TO_VK[k] for k in (29, 97, 42, 54, 30, 103, 105, 111)],
                         [162, 163, 160, 161, 65, 38, 37, 46])
        self.assertNotIn(116, EV_TO_VK)  # power


@unittest.skipUnless(importlib.util.find_spec("gi"), "requires PyGObject")
class PortalTest(unittest.TestCase):
    def setUp(self):
        from gi.repository import GLib, Gio
        self.glib = GLib
        self.bus = Mock()
        with patch.object(Gio, "bus_get_sync", return_value=self.bus):
            self.portal = Portal(0)
        self.portal.loop = Mock()
        self.emit = self.enterContext(patch("input_capture.emit"))

    def mock_call(self, version):
        self.sent = []
        def method(*args):
            self.sent.append((args[3], args[4].unpack() if args[4] else ()))
            reply = Mock()
            reply.unpack.return_value = ((version,) if args[3] == "Get" else
                                         ({"session_handle": "/session"},) if args[3] == "CreateSession2"
                                         else ("/test",))
            return reply
        self.bus.call_sync.side_effect = method

    def response(self, code, **result):
        args = Mock()
        args.unpack.return_value = (code, result)
        self.portal.signal(None, None, "/test", REQUEST, "Response", args)

    def test_authorization_and_barrier_requests_have_the_portal_signatures(self):
        self.mock_call(2)
        p = self.portal
        p.start()
        self.assertEqual([a for a, _ in self.sent], ["Get", "CreateSession2", "Start"])
        self.assertEqual(self.sent[-1][1][-1]["capabilities"], 3)
        self.response(0, capabilities=3)
        self.assertEqual(self.sent[-1][0], "GetZones")
        self.response(0, zones=[(640, 480, -640, 0)], zone_set=42)
        self.assertEqual(self.sent[-1][0], "SetPointerBarriers")
        self.assertEqual(self.sent[-1][1][-2:], ([dict(barrier_id=1, position=(0, 0, 0, 479))], 42))
        p.receiver = Mock()
        self.response(0, failed_barriers=[])
        self.assertEqual(self.sent[-1][0], "Enable")
        self.emit.assert_called_once_with("ready")
        p._capture("Activated", dict(activation_id=66, barrier_id=1, cursor_position=(0, 120)))
        self.emit.assert_called_with("enter", side=0, fraction=.25, activation=66)
        with patch("os.read", side_effect=[b"return 65 0.5\nreturn 6", b"6 0.25\n"]):
            p._control()
            self.assertTrue(p.active)
            p._control()
        self.assertIsNone(p.active)
        self.assertEqual(self.sent[-1], ("Release", ("/session", {"activation_id": 66, "cursor_position": (-8., 119.75)})))
        self.emit.assert_called_with("leave", activation=66)
        p._capture("ZonesChanged", {})
        self.assertEqual(self.sent[-1][0], "GetZones")

    def test_v1_denied_and_incomplete_permissions_end_without_input(self):
        self.mock_call(1)
        p = self.portal
        p.start()
        self.assertEqual(self.sent[-1][0], "CreateSession")
        self.response(0, session_handle="/session", capabilities=2)
        self.assertTrue(p._stopped)
        self.assertIsNone(p.receiver)
        self.emit.assert_not_called()

    def test_refusal_never_falls_through_to_another_method(self):
        self.mock_call(2)
        self.portal.start()
        self.response(1)
        self.assertTrue(self.portal._stopped)
        self.assertEqual(self.sent[-1][0], "Start")
        self.emit.assert_not_called()

    def test_unknown_edge_foreign_session_and_compositor_release(self):
        self.mock_call(2)
        p = self.portal
        p.receiver = Mock()
        p.session = "/one"
        p.edges = barriers([(1200, 960, 0, 0)], 0)
        args = Mock()
        args.unpack.return_value = "/two", {"activation_id": 11, "barrier_id": 1}
        p.signal(None, None, "/path", CAPTURE, "Activated", args)
        self.assertIsNone(p.active)
        p._capture("Activated", dict(activation_id=12, barrier_id=0))
        self.assertEqual(self.sent[-1][0], "Release")
        self.emit.assert_not_called()
        p._capture("Activated", dict(activation_id=13, barrier_id=1))
        p._capture("Deactivated", dict(activation_id=12))
        self.assertEqual(p.active[0], 13)
        p._capture("Deactivated", dict(activation_id=13))
        self.assertIsNone(p.active)
        p.signal(None, None, "/one", SESSION, "Closed", None)
        self.assertTrue(p._stopped)


@unittest.skipUnless(ct.util.find_library("ei") and ct.util.find_library("eis"), "requires libei and libeis")
class SyntheticEis(unittest.TestCase):
    """Private EIS server offers synthetic relative pointer and keyboard devices."""
    def setUp(self):
        lib = self.lib = ct.CDLL("libeis.so.1")
        ptr, num = ct.c_void_p, ct.c_int
        def bind(name, ret, *args):
            fn = getattr(lib, "eis_" + name)
            fn.argtypes = [ptr, *args]
            fn.restype = ret
        for name in ("new", "get_event", "event_get_client", "event_get_seat", "seat_new_device",
                     "event_unref", "unref", "seat_unref", "device_unref"):
            bind(name, ptr)
        for name in ("setup_backend_fd", "backend_fd_add_client", "get_fd", "event_get_type"):
            bind(name, num)
        for name in ("dispatch", "client_connect", "seat_add", "device_add", "device_resume", "device_stop_emulating"):
            bind(name, None)
        for name in ("seat_configure_capability", "device_configure_type", "device_configure_capability", "device_start_emulating"):
            bind(name, None, num)
        bind("device_frame", None, ct.c_uint64)
        bind("client_new_seat", ptr, ct.c_char_p)
        bind("device_configure_name", None, ct.c_char_p)
        bind("device_keyboard_key", None, num, ct.c_bool)
        bind("device_button_button", None, num, ct.c_bool)
        bind("device_scroll_discrete", None, num, num)
        bind("device_pointer_motion", None, ct.c_double, ct.c_double)
        bind("event_seat_has_capability", ct.c_bool, num)
        self.ctx = lib.eis_new(None)
        self.assertTrue(self.ctx)
        self.addCleanup(lib.eis_unref, self.ctx)
        self.assertEqual(lib.eis_setup_backend_fd(self.ctx), 0)
        self.devices = []
        self.received = []

    def server_events(self):
        lib, ctx = self.lib, self.ctx
        lib.eis_dispatch(ctx)
        while event := lib.eis_get_event(ctx):
            try:
                kind = lib.eis_event_get_type(event)
                if kind == 1:
                    client = lib.eis_event_get_client(event)
                    lib.eis_client_connect(client)
                    seat = lib.eis_client_new_seat(client, b"Test seat")
                    for cap in (1, 4, 16, 32):
                        lib.eis_seat_configure_capability(seat, cap)
                    lib.eis_seat_add(seat)
                    self.addCleanup(lib.eis_seat_unref, seat)
                if kind == 3:
                    seat = lib.eis_event_get_seat(event)
                    for caps in ((1, 16, 32), (4,)):
                        if not all(lib.eis_event_seat_has_capability(event, cap) for cap in caps):
                            continue
                        dev = lib.eis_seat_new_device(seat)
                        self.devices.append(dev)
                        self.addCleanup(lib.eis_device_unref, dev)
                        lib.eis_device_configure_type(dev, 1)
                        lib.eis_device_configure_name(dev, b"simulated")
                        for cap in caps:
                            lib.eis_device_configure_capability(dev, cap)
                        lib.eis_device_add(dev)
                        lib.eis_device_resume(dev)
            finally:
                lib.eis_event_unref(event)

    def dispatch(self):
        select.select([self.lib.eis_get_fd(self.ctx), self.receiver.fd], [], [], .025)
        self.server_events()
        self.receiver.dispatch(lambda name, **kw: self.received.append(dict(action=name, **kw)))

    def test_only_current_activation_produces_keyboard_mouse_and_exit(self):
        lib = self.lib
        self.receiver = Receiver(lib.eis_backend_fd_add_client(self.ctx))
        self.addCleanup(self.receiver.close)
        for _ in range(25):
            self.dispatch()
            if self.devices:
                break
        self.assertEqual(len(self.devices), 2)
        for _ in range(5):
            if self.receiver.ready:
                break
            self.dispatch()
        self.assertTrue(self.receiver.ready)
        pointer, keyboard = self.devices
        for sequence in (4, 5):
            self.receiver.select(5)
            for dev in self.devices:
                lib.eis_device_start_emulating(dev, sequence)
            lib.eis_device_pointer_motion(pointer, 9., -7.)
            lib.eis_device_button_button(pointer, 0x110, True)
            lib.eis_device_scroll_discrete(pointer, 0, -120)
            lib.eis_device_frame(pointer, time.monotonic_ns() // 1000)
            lib.eis_device_keyboard_key(keyboard, 30, True)
            lib.eis_device_keyboard_key(keyboard, 88, True)
            lib.eis_device_frame(keyboard, time.monotonic_ns() // 1000)
            for _ in range(5):
                self.dispatch()
                if self.received:
                    break
            if sequence == 4:
                self.assertFalse(self.received)
                for dev in self.devices:
                    lib.eis_device_stop_emulating(dev)
        self.assertEqual(self.received, [
            dict(action="motion", x=9, y=-7), dict(action="button", button=0, down=True),
            dict(action="scroll", x=0, y=120), dict(action="key", vk=65, down=True), dict(action="leave")])

    @unittest.skipUnless(shutil.which("dbus-daemon") and importlib.util.find_spec("gi") and
                         Path("/usr/share/dbus-1/interfaces/org.freedesktop.portal.InputCapture.xml").exists(),
                         "requires portal introspection and a private D-Bus daemon")
    def test_helper_over_private_bus_with_fd_passing(self):
        import json
        from gi.repository import Gio, GLib
        import warnings
        self.enterContext(warnings.catch_warnings())
        warnings.filterwarnings("ignore", category=DeprecationWarning, module="gi.events")
        var = GLib.Variant
        daemon = self.enterContext(subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                                                    stdout=subprocess.PIPE, text=True))
        self.addCleanup(daemon.terminate)
        address = daemon.stdout.readline().strip()
        self.assertTrue(address.startswith("unix:"))
        flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        bus = Gio.DBusConnection.new_for_address_sync(address, flags, None, None)
        self.addCleanup(bus.close_sync, None)
        dbus = "org.freedesktop.DBus"
        self.assertEqual(bus.call_sync(dbus, "/org/freedesktop/DBus", dbus, "RequestName",
                                       var("(su)", (PORTAL, 0)), None, 0, 1000, None).unpack(), (1,))
        xml = Path("/usr/share/dbus-1/interfaces/org.freedesktop.portal.InputCapture.xml").read_text()
        interface = Gio.DBusNodeInfo.new_for_xml(xml).lookup_interface(CAPTURE)
        version = 2 if interface.lookup_method("CreateSession2") else 1
        session, calls = "/test/key_mouse", []
        handle = var("o", session)
        caps = var("u", 3)

        def serve(conn, sender, path, iface, method, parameters, invocation):
            args = parameters.unpack()
            calls.append((method, args))
            if method == "ConnectToEIS":
                fd = self.lib.eis_backend_fd_add_client(self.ctx)
                fds = Gio.UnixFDList.new_from_array([fd])
                invocation.return_value_with_unix_fd_list(var("(h)", (0,)), fds)
            elif method == "CreateSession2":
                invocation.return_value(var("(a{sv})", (dict(session_handle=handle),)))
            elif method in ("Enable", "Release", "Close"):
                invocation.return_value(None)
            else:
                result = {
                    "Start": dict(capabilities=caps),
                    "CreateSession": dict(session_handle=handle, capabilities=caps),
                    "GetZones": dict(zones=var("a(uuii)", [(1280, 720, 0, 0)]), zone_set=var("u", 9)),
                    "SetPointerBarriers": dict(failed_barriers=var("au", [])),
                }[method]
                request = f"/request/r{len(calls)}"
                invocation.return_value(var("(o)", (request,)))
                conn.emit_signal(sender, request, REQUEST, "Response", var("(ua{sv})", (0, result)))

        bus.register_object(PATH, interface, serve, lambda *_: var("u", version), None)
        close = Gio.DBusNodeInfo.new_for_xml(f'<node><interface name="{SESSION}">'
                                            '<method name="Close"/></interface></node>')
        bus.register_object(session, close.interfaces[0], serve, None, None)
        worker = Path(__file__).resolve().parents[1] / "src/input_capture.py"
        child = self.enterContext(subprocess.Popen([sys.executable, "-B", str(worker), "0"],
            env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS=address), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0))
        self.addCleanup(child.kill)
        self.addCleanup(child.stdin.close)
        main = GLib.MainContext.default()
        deadline = time.monotonic() + 6

        def next_action():
            while time.monotonic() < deadline:
                while main.pending():
                    main.iteration(False)
                self.server_events()
                if select.select([child.stdout], [], [], .01)[0]:
                    raw = child.stdout.readline()
                    return json.loads(raw) if raw else None
            self.fail(f"Private portal timeout {calls}")

        self.assertEqual(next_action(), dict(action="ready"), calls)
        self.assertEqual(calls[-1][0], "Enable")
        self.assertEqual(len(self.devices), 2)
        options = dict(activation_id=var("u", 22), barrier_id=var("u", 1), cursor_position=var("(dd)", (1280., 360.)))
        bus.emit_signal(None, PATH, CAPTURE, "Activated", var("(oa{sv})", (session, options)))
        self.assertEqual(next_action(), dict(action="enter", side=0, fraction=.5, activation=22))
        for device in self.devices:
            self.lib.eis_device_start_emulating(device, 22)
        self.lib.eis_device_pointer_motion(self.devices[0], 8., -10.)
        self.lib.eis_device_frame(self.devices[0], time.monotonic_ns() // 1000)
        self.assertEqual(next_action(), dict(action="motion", activation=22, x=8., y=-10.))
        child.stdin.write(b"return 22 0.25\n")
        self.assertEqual(next_action(), dict(action="leave", activation=22))
        self.assertEqual(calls[-1][0], "Release")
        child.stdin.close()
        self.assertIsNone(next_action())
        self.assertEqual(calls[-1][0], "Close")
        self.assertEqual(child.wait(2), 0, child.stderr.read())

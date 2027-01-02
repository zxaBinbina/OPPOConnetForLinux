"""Synthetic user identities, strict control messages and a local TLS uplink."""
import base64
import json
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock

from PySide6.QtCore import QObject
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistant_pair import AssistantPair, control, encoder, identity, listen, UPLINK, PAIR
from assistant_models import NEXT, ModelError
from native_backend import NativePaths
from oppo_account import AccountSessionStore


PC = "A2150000ABCD"
PHONE = "phone-8234"


def synthetic():
    return dict(countryCode="CN", brand="Heytap", user=dict(ssoId="123456789"),
                token="just-a-local-test-value", expirationDate=time.time() + 1000)


class Wire(unittest.TestCase):
    def test_uplink_never_follows_redirects_or_replays_the_header(self):
        import asyncio
        from assistant_pair import _direct_connection
        from websockets.sync.server import serve
        from websockets.exceptions import InvalidStatus
        seen = []

        def redirect(connection, request):
            seen.append(request.path)
            response = connection.respond(307, "redirect")
            response.headers["Location"] = "/other"
            return response

        async def run(port):
            async with _direct_connection(f"ws://127.0.0.1:{port}/first", proxy=None,
                                          additional_headers={"Authorization": "Bearer synthetic"},
                                          open_timeout=3, close_timeout=1):
                self.fail("redirect must be rejected")

        with serve(lambda _: None, "127.0.0.1", 0, process_request=redirect) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with self.assertRaises(InvalidStatus):
                    asyncio.run(run(server.socket.getsockname()[1]))
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(seen, ["/first"])

    def test_stop_cancels_an_inflight_pairing_handshake(self):
        import asyncio
        stop, ended = threading.Event(), threading.Event()
        agent = identity(PC, synthetic())

        class Connecting:
            async def __aenter__(self):
                stop.set()
                try:
                    await asyncio.wait_for(asyncio.Event().wait(), 2)
                finally:
                    ended.set()

            async def __aexit__(self, *args):
                pass

        with patch("assistant_pair._direct_connection", return_value=Connecting()) as conn:
            listen(agent, synthetic()["token"], stop, self.fail)
            self.assertTrue(ended.is_set())
            listen(agent, synthetic()["token"], stop, self.fail)
            conn.assert_called_once()

    def test_local_identity_fields_match_url_search_params(self):
        agent = identity(PC, synthetic())
        self.assertEqual(agent.pc, "a2150000abcd15e2b0d3")
        self.assertEqual(agent.uplink, UPLINK + "deviceId=" + agent.pc + "&clientType=PC")
        self.assertEqual(agent.qr("设备 &~*", 444), PAIR + "dvd=" + agent.pc
                         + "&acc=15e2b0d3&exp=444&dvn=%E8%AE%BE%E5%A4%87+%26%7E*")
        self.assertNotIn("dvn", agent.qr("bad\nname", 777))
        self.assertNotIn(PC.lower(), repr(agent))
        for bad in ({"user": None}, {"countryCode": "US"}, {"brand": "other"}):
            with self.assertRaises(ModelError):
                identity(PC, synthetic() | bad)
        with self.assertRaises(ModelError):
            identity("invalid-device", synthetic())

    def test_control_filters_invalid_target_failed_bind_and_arbitrary_data(self):
        pc = identity(PC, synthetic()).pc
        base = dict(pcDeviceId=pc, mobileDeviceId=PHONE)
        self.assertEqual(control(json.dumps(dict(cmd="connected", data={"deviceId": pc})), pc),
                         ("ready", ""))
        for cmd, event in (("BIND_SUCCESS", "bound"), ("bindGaSuccess", "bound"), ("gaUnBind", "unbound")):
            body = json.dumps(dict(cmd=cmd, data=base))
            for frame in (body, json.dumps(dict(data=body)), json.dumps(dict(type=1, cmd=cmd, data=base)),
                          json.dumps(dict(type=1, data=base64.b64encode(body.encode()).decode())),
                          json.dumps(dict(type=1, data=list(body.encode())))):
                self.assertEqual(control(frame, pc), (event, PHONE))
        for obj in (dict(cmd="bindSuccess"), dict(cmd="CONNECT_CREATE", data=base),
                    dict(type=0, cmd="bindSuccess", data=base),
                    dict(cmd="connected", deviceId="wrong"),
                    dict(cmd="bindSuccess", data=base, pcDeviceId="wrong"),
                    dict(cmd="bindSuccess", data=base | dict(phoneDeviceId="mismatch")),
                    dict(cmd="bindSuccess", data=base | dict(mobileDeviceId=pc)),
                    dict(cmd="bindSuccess", data=base | dict(success=False)),
                    dict(cmd="bindSuccess", data=base, code=401),
                    dict(cmd="bindSuccess", data=base, type="1"), dict(data=[None, {}])):
            self.assertIsNone(control(json.dumps(obj), pc))
        for raw in ("not-json", "", b"bytes", "[]" * 60000):
            self.assertIsNone(control(raw, pc))

    def test_only_control_frames_reach_pairing_over_tls(self):
        from assistant_pair import _direct_connection as connect
        from websockets.sync.server import serve
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key = root / "key.pem"
        cert = root / "cert.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-nodes", "-days", "1", "-keyout", key, "-out", cert, "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        seen, received, reports, stop = [], [], [], threading.Event()
        agent = identity(PC, synthetic())
        token = synthetic()["token"]

        def serve_control(ws):
            seen.append((ws.request.path, ws.request.headers.get("Authorization")))
            ws.send(json.dumps(dict(cmd="connected", deviceId=agent.pc)))
            ws.send(json.dumps(dict(cmd="CONNECT_CREATE", sessionId="test")))
            ws.send(json.dumps(dict(type=0, sessionId="test", data=dict(cmd="message", text="not forwarded"))))
            ws.send(json.dumps(dict(cmd="BIND_SUCCESS", data=dict(pcDeviceId=agent.pc, phoneDeviceId=PHONE))))
            try:
                received.append(ws.recv(timeout=1))
            except Exception:
                pass

        def report(*event):
            reports.append(event)
            if event[0] == "bound":
                stop.set()

        with serve(serve_control, "127.0.0.1", 0, ssl=ctx) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.socket.getsockname()[1]

            def local_connect(url, **kw):
                self.assertEqual(url, agent.uplink)
                self.assertIsNone(kw["proxy"])
                return connect(url.replace(UPLINK.split("/pc-agent")[0], f"wss://127.0.0.1:{port}"),
                               ssl=ssl.create_default_context(cafile=str(cert)), **kw)

            try:
                with patch("assistant_pair._direct_connection", side_effect=local_connect):
                    listen(agent, token, stop, report)
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(seen, [(agent.uplink.split(".com")[1], "Bearer " + token)])
        self.assertFalse(received)
        self.assertEqual(reports, [("ready", ""), ("bound", PHONE)])


class Pairing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["pair", "-platform", "offscreen"])
        try:
            encoder()
        except OSError:
            raise unittest.SkipTest("libqrencode is optional")

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ui = ui = QObject()
        ui.paths = NativePaths(*(root / k for k in ("config", "run", "dl", "bin", "log")))
        ui.paths.prepare()
        self.session = synthetic()
        ui.account_store = AccountSessionStore(ui.paths.config)
        ui.account_store.save_session(self.session)
        ui.computerName = "Linux 配对样本"
        (ui.paths.config / "device-id.txt").write_text(PC)
        ui.assistant = MagicMock(lane=NEXT, allowed=True)
        self.pair = AssistantPair(ui)
        self.addCleanup(self.pair.shutdown)
        self.listeners = []

        def local(address, token, stop, report):
            self.listeners.append((stop, report))
            report("ready")
            stop.wait(timeout=5)

        self.listen = self.enterContext(patch("assistant_pair.listen", side_effect=local))

    def wait(self, phase):
        for _ in range(130):
            QTest.qWait(10)
            if self.pair.phase == phase:
                return
        self.fail("Pairing timeout, " + self.pair.status)

    def test_requires_entitlement_and_current_account(self):
        p = self.pair
        p.history()
        self.listen.assert_not_called()
        self.ui.assistant.allowed = False
        p.start()
        self.assertIn("资格", p.status)
        self.listen.assert_not_called()
        self.ui.assistant.allowed = True
        p.start()
        self.wait("scan")
        old_tag = p._tag
        updated = self.session | dict(token="new-token")
        self.ui.account_store.save_session(updated)
        p.check_account(updated)
        self.assertFalse(p.active or p.qr)
        self.assertTrue(self.listeners[0][0].is_set())
        p._handle(old_tag, "bound", PHONE)
        self.assertFalse(p.paired or p._cache(self.session).exists())

    def test_qr_deadline_and_invalidated_generation(self):
        p = self.pair
        p.start()
        self.wait("scan")
        self.assertTrue(298 <= p.remaining <= 300)
        raw = base64.b64decode(p.qr.split(",")[1])
        img = QImage.fromData(raw)
        self.assertEqual(img.width(), p.modules)
        self.assertEqual(img.pixelColor(3, 3).name(), "#ffffff")
        self.assertEqual(img.pixelColor(4, 4).name(), "#000000")
        old_tag = p._tag
        p._expires -= 301000
        p._check()
        self.assertFalse(p.active or p.qr)
        self.assertEqual(p.phase, "expired")
        p.start()
        self.wait("scan")
        p._handle(old_tag, "bound", PHONE)
        self.assertEqual(p.phase, "scan")
        p._limit = time.monotonic() - 1
        p._handle(p._tag, "bound", PHONE)
        self.assertFalse(p.paired)
        self.assertFalse(p._cache(self.session).exists())

    def test_cache_contains_only_binding_record_and_forget_is_local(self):
        p = self.pair
        p.start()
        self.wait("scan")
        self.listeners[0][1]("bound", PHONE)
        self.wait("bound")
        self.assertFalse(p.active or p.qr)
        self.assertEqual(p.paired, "…8234")
        path = p._cache(self.session)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(set(json.loads(path.read_text())), {"pcDeviceId", "mobileDeviceId", "confirmedAt"})
        self.assertNotIn(self.session["token"], path.read_text())
        p.close()
        self.assertFalse(p.paired)
        p.history()
        self.assertEqual(p.paired, "…8234")
        p.forget()
        self.assertFalse(path.exists() or p.paired)
        self.listen.assert_called_once()

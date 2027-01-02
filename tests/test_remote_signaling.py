"""Local-only remote signaling transport and lifecycle tests."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths
from remote_cloud import fetch_cloud
from remote_worker import Worker, direct_connection
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus


class Signaling(unittest.TestCase):
    def setUp(self):
        self.root = root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = NativePaths(*(root / name for name in ("cfg", "run", "dl", "exe", "log")))
        paths.prepare()
        with patch("remote_worker.MonitorAudio.available", return_value=False):
            self.w = worker = Worker(paths)
        self.addCleanup(worker.browsing.close)
        self.addCleanup(worker.sdk.close)
        worker.receiver.enabled = True
        worker.sdk.pump = Mock()
        worker.register_sdk = Mock(return_value=True)
        self.enterContext(patch.object(type(worker.sdk), "ready", new_callable=PropertyMock, return_value=True))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.client = Mock()
        self.client.websocket.return_value = ("wss://example.invalid/test?synthetic-private", "local")
        self.client.crypto.envelope.side_effect = lambda reply, **kw: (dict(reply=reply), None)

    def test_cancels_pending_handshake_on_reload_shutdown_or_changed_account(self):
        for reason in ("reload", "account", "shutdown"):
            with self.subTest(reason=reason):
                w = self.w
                w.account_revision = w.revision()
                cancelled = []

                async def opening(*args, **kwargs):
                    if reason == "account":
                        w.account_store.session_path.write_text("{}")
                    else:
                        w.actions.put(reason)
                    try:
                        await asyncio.wait_for(asyncio.Event().wait(), timeout=2)
                    finally:
                        cancelled.append(True)

                with patch("remote_worker.direct_connection", side_effect=opening):
                    w.connected(self.client)
                self.assertEqual(cancelled, [True])
                self.assertEqual(w.shutdown, reason == "shutdown")
                self.client.set_receiver_ready.assert_not_called()
                self.assertEqual(self.stdout.getvalue(), "")

    def test_suppresses_command_received_across_logout_or_reload(self):
        for reason in ("account", "reload", "disconnect"):
            with self.subTest(reason=reason):
                w = self.w
                w.account_revision = w.revision()
                connection = AsyncMock()
                turns = []

                async def receive():
                    turns.append(True)
                    if len(turns) > 1:
                        w.actions.put("reload")
                    elif reason == "account":
                        w.account_store.session_path.write_text("{}")
                    else:
                        w.actions.put(reason)
                    return "{}"

                connection.recv.side_effect = receive
                with patch.object(w, "_dial", return_value=connection), patch("remote_worker.decode_forward") as decode:
                    w.connected(self.client)
                decode.assert_not_called()
                connection.close.assert_awaited_once()
                self.assertEqual(len(turns), 2 if reason == "disconnect" else 1)
        self.assertNotIn("synthetic-private", self.stdout.getvalue())

    def test_retains_exact_account_revision_before_registration(self):
        p = self.w.account_store.session_path
        p.write_text("{}")
        self.w.account_revision = self.w.revision()
        replacement = p.with_suffix(".new")
        replacement.write_text("{}")
        os.utime(replacement, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns))
        os.replace(replacement, p)
        self.w.connected(self.client)
        self.client.websocket.assert_not_called()

    def test_no_redirect_on_registration_even_to_another_local_path(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                seen.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/other")
                self.end_headers()

            def do_GET(self):
                seen.append(self.path)
                self.send_error(404)

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
            thread.start()
            try:
                with self.assertRaises(HTTPError) as error:
                    fetch_cloud("http://127.0.0.1:%d/first" % server.server_port, {"TEST": "demo"}, b"{}")
                self.assertEqual(error.exception.code, 302)
                error.exception.close()
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(seen, ["/first"])

    def test_no_websocket_redirect_no_availability_or_private_logs(self):
        seen = []

        async def redirect(conn, request):
            seen.append(request.path)
            response = conn.respond(307, "redirect")
            response.headers["Location"] = "/second"
            return response

        async def run():
            async with serve(self.fail, "127.0.0.1", 0, process_request=redirect) as server:
                port = server.sockets[0].getsockname()[1]
                url = f"ws://127.0.0.1:{port}/first?synthetic-private"
                await self.w._signal(self.client, url, "local")

        with self.assertRaises(InvalidStatus):
            asyncio.run(asyncio.wait_for(run(), timeout=5))
        self.client.set_receiver_ready.assert_not_called()
        self.assertEqual(seen, ["/first?synthetic-private"])
        self.assertNotIn("synthetic-private", self.stderr.getvalue() + self.stdout.getvalue())

    def test_local_tls_session_pumps_sdk_handles_heartbeats_and_replies(self):
        key, cert = self.root / "key.pem", self.root / "cert.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-nodes", "-days", "1", "-keyout", key, "-out", cert, "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        client_tls = ssl.create_default_context(cafile=str(cert))
        seen, replies = [], []
        w = self.w
        w.receiver.command = Mock(return_value=dict(clientCode="200", id="demo"))
        w.sdk.request_pending = True

        async def phone(ws):
            seen.append(ws.request.path)
            await ws.send("healthy")
            await ws.send('{"command":"HEALTHY"}')
            await ws.send('{"Type":1,"Parameters":["alive"]}')
            await ws.send("invalid")
            await ws.send('{"fixture":"ignore"}')
            await ws.send('{"fixture":"keep"}')
            replies.append(json.loads(await asyncio.wait_for(ws.recv(), timeout=4)))
            w.actions.put("reload")
            await ws.wait_closed()

        def local(url, **kw):
            self.assertIsNone(kw["proxy"])
            return direct_connection(url, ssl=client_tls, **kw)

        async def run():
            async with serve(phone, "127.0.0.1", 0, ssl=tls) as server:
                port = server.sockets[0].getsockname()[1]
                url = f"wss://127.0.0.1:{port}/first?synthetic-private"
                await w._signal(self.client, url, "local")

        with patch("remote_worker.direct_connection", side_effect=local), patch(
                "remote_worker.decode_forward", side_effect=[
                ("NOTIFY_DATA", "wrong", {"command": "9001"}),
                ("FORWARD_DATA", "demo", {"command": "test"})]) as decode:
            asyncio.run(asyncio.wait_for(run(), timeout=8))
        self.assertEqual(seen, ["/first?synthetic-private"])
        self.assertEqual(replies, [dict(reply=dict(clientCode="200", id="demo"))])
        self.assertEqual(decode.call_count, 2)
        self.assertEqual(w.cloud_events["cloud_message_rejected"], 1)
        self.assertGreaterEqual(w.sdk.pump.call_count, 6)
        self.client.set_receiver_ready.assert_called_once_with(True)
        w.receiver.command.assert_called_once_with({"command": "test"}, "demo", enqueue_browse=w.enqueue_browse)
        self.assertNotIn("synthetic-private", self.stderr.getvalue() + self.stdout.getvalue())

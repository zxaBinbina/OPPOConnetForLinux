"""In-memory account and loopback-only streaming tests. No cloud calls."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistant_models import (ADAPTOR, Client, ModelError, Request, Stream, Transport, completion, endpoint,
                              entitlement, official_client, precheck)

SESSION = dict(token="testaccounttoken", user=dict(ssoId="testaccountid"), countryCode="CN")
CLIENT = Client("application", (("model", "Example"),))
QUESTION = [{"role": "user", "content": "hello"}]


def line(obj):
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\r\n\r\n").encode()


SSE = (b": ping\n\n" + line(dict(choices=[dict(delta=dict(content="你"))])) +
       line(dict(code=0, data=dict(choices=[dict(delta=dict(content="好"), finish_reason="stop")]))) +
       line(dict(usage=dict(promptTokens=7, completionTokens=5))) + b"data: [DONE]\n\n")


class Models(unittest.TestCase):
    def test_public_client_metadata_from_local_package_only(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertIsNone(official_client(root))
        path = root / "work/windows/resources/generic-agent-ts/dist"
        (path / "config").mkdir(parents=True)
        (path / "config/default_model_options.json").write_text(json.dumps([
            dict(modelId="model", displayName="Example"), {"modelId": "bad\r\nname"}]))
        (path / "cli.js").write_text('throw Error("do not execute"); var ENDUSER_APP_ID = "application";')
        official_client.cache_clear()
        self.assertEqual(official_client(root), CLIENT)

    def test_requires_explicit_entitlement_and_no_account_redirects(self):
        check = precheck(CLIENT, SESSION)
        self.assertEqual(check.url, ADAPTOR + "/precheck")
        self.assertEqual(check.body, b"{}")
        self.assertTrue(entitlement(b'{"code":"0","data":{"allowed":true}}'))
        self.assertTrue(entitlement(b'{"allowed":true}'))
        for value in [b'{"allowed":false}', b"{}", b"null", b'{"allowed":"yes"}',
                      b'{"code":-12003,"allowed":true}', b'{"error":{"code":"-12001"}}', b'{"code":"ok"}']:
            with self.assertRaises(ModelError):
                entitlement(value)
        with self.assertRaises(ModelError):
            entitlement(b'{"allowed":true}', 302)
        for session in [None, SESSION | dict(countryCode="US"), SESSION | dict(user={}), SESSION | dict(token="a\nb")]:
            with self.assertRaises(ModelError):
                precheck(CLIENT, session)
        request = completion("model", QUESTION, client=CLIENT, session=SESSION)
        payload = json.loads(request.body)
        self.assertEqual(payload["extra"], {"aiFeature": "OPPO_CONNECT_PC"})
        self.assertTrue(payload["stream_options"]["include_usage"])
        self.assertEqual(request.headers["X-Account-Token"], SESSION["token"])
        self.assertTrue(request.headers["recordId"].startswith("oppo-connect-"))
        self.assertNotIn(SESSION["token"], repr(request))
        self.assertNotIn(SESSION["token"], request.url)
        self.assertNotIn(SESSION["token"].encode(), request.body)
        with self.assertRaises(ModelError):
            completion("model", QUESTION, client=CLIENT, session=SESSION, base="https://elsewhere.invalid/")
        with self.assertRaises(ModelError):
            completion("unknown", QUESTION, client=CLIENT, session=SESSION)

    def test_custom_providers_require_tls_or_loopback_and_never_inherit_account_headers(self):
        for url in ["http://localhost:987/v1", "http://[::1]:8000", "http://127.0.0.1/v1", "https://provider.example/v1/"]:
            self.assertTrue(endpoint(url).endswith("/chat/completions"))
        for url in ["http://10.0.0.1/v1", "file:///tmp", "https://x?key=y", "http://user@localhost",
                    "https://one\\two", "https://x:99999", "http://localhost.example", "https://x/./q",
                    "https://x/\n", ADAPTOR, "http://[invalid:3]"]:
            with self.assertRaises(ModelError, msg=url):
                endpoint(url)
        url = "https://provider.example/v1/chat/completions"
        self.assertEqual(endpoint(url), url)
        req = completion("vendor/test:v1", QUESTION, base=url, secret="example")
        self.assertEqual(req.headers["Authorization"], "Bearer example")
        self.assertFalse(req.headers.keys() & {"X-Account-Token", "X-Heytap-Account-Device-Id"})
        self.assertNotIn("example", str(req.body))
        self.assertNotIn("extra", json.loads(req.body))
        for kwargs in [dict(session=SESSION), dict(secret="a b")]:
            with self.assertRaises(ModelError):
                completion("model", QUESTION, base=url, **kwargs)

    def test_split_utf8_ignored_reasoning_usage_and_interruption(self):
        for size in (1, 7, 55, len(SSE)):
            parser = Stream()
            out = "".join(parser.feed(SSE[n:n+size]) for n in range(0, len(SSE), size))
            self.assertEqual(out + parser.feed(b"", True), "你好")
            self.assertEqual(parser.tokens, 12)
        raw = dict(data=dict(choices=[dict(message=dict(content="ok", reasoning_content="private"))],
                             usage=dict(total_tokens=14)))
        parser = Stream()
        self.assertEqual(parser.feed(json.dumps(raw).encode(), True), "ok")
        self.assertEqual(parser.tokens, 14)
        for raw in [b"null", b"{}", b"data: {", b'data: {"code":-12001}\n',
                    b'event: error\ndata: {"code":-20005}\n', b'data: [DONE]\n',
                    line(dict(choices=[dict(delta=dict(content="half"))]))]:
            with self.assertRaises(ModelError):
                Stream().feed(raw, True)

    def test_collects_tool_requests_without_executing_them(self):
        parser = Stream()
        for call in [dict(index=0, id="a", function=dict(name="file", arguments='{"name":')),
                     dict(index=0, function=dict(arguments='"x"}'))]:
            parser.feed(line(dict(choices=[dict(delta=dict(tool_calls=[call]))])))
        self.assertFalse(parser.feed(b"data: [DONE]\n", True))
        self.assertEqual(parser.calls, {0: dict(id="a", name="file", arguments='{"name":"x"}')})


class Loopback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QApplication(["assistant", "-platform", "offscreen"])

    def test_real_http_stream_redirect_denial_and_cancellation(self):
        seen = []
        hold = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                seen.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
                if self.path.startswith("/redirect"):
                    self.send_response(307)
                    self.send_header("Location", "/elsewhere")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                body = b'{"allowed":true}' if self.path == "/check" else SSE
                self.wfile.write(body[:3])
                self.wfile.flush()
                if self.path.startswith("/wait"):
                    hold.wait(3)
                    return
                self.wfile.write(body[3:])

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(hold.set)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:" + str(server.server_port)
        transport = Transport(self.app)
        self.addCleanup(transport.deleteLater)
        loop = QEventLoop()
        results, errors, chunks = [], [], []
        transport.completed.connect(lambda *args: (results.append(args), loop.quit()))
        transport.failed.connect(lambda *args: (errors.append(args), loop.quit()))
        transport.chunk.connect(lambda *args: chunks.append(args))
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)

        def run(tag, request):
            transport.submit(tag, request)
            timer.start(4000)
            loop.exec()
            self.assertTrue(timer.isActive())
            timer.stop()

        run("entitlement", Request(base + "/check", {}, b"{}", True))
        run("ok", completion("model", QUESTION, base=base))
        self.assertFalse(errors)
        self.assertEqual(results, [("entitlement", 0, []), ("ok", 12, [])])
        self.assertEqual("".join(text for _, text in chunks), "你好")
        run("denied", completion("model", QUESTION, base=base + "/redirect", secret="mock-api-key"))
        self.assertIn("307", errors[-1][1])
        self.assertFalse(any(path == "/elsewhere" for path, _, _ in seen))
        self.assertTrue(all("X-Account-Token" not in headers for _, headers, _ in seen))
        transport.submit("cancel", completion("model", QUESTION, base=base + "/wait"))
        QTimer.singleShot(80, loop.quit)
        loop.exec()
        transport.cancel()
        hold.set()
        run("last", completion("model", QUESTION, base=base))
        self.assertEqual(results[-1], ("last", 12, []))
        self.assertEqual(len(errors), 1)
        self.assertFalse(any("cancel" in row for row in results + chunks))

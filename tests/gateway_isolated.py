"""Optional interop fixture. Run via scripts/test-gateway-isolated.sh only."""
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import threading
import time

from PySide6.QtCore import QCoreApplication, QObject
from PySide6.QtTest import QTest

from assistant_gateway import Gateway
from oppo_account import AccountSessionStore


class Model(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if self.path != "/v1/chat/completions" or not 1 <= length <= 4_000_000:
            return self.send_error(400)
        req = json.loads(self.rfile.read(length))
        if req.get("model") != "fixture" or not req.get("stream"):
            return self.send_error(400)
        delta = {"role": "assistant", "content": "本机回复"}
        msg = {"id": "test", "object": "chat.completion.chunk", "created": int(time.time()),
               "model": "fixture", "choices": [{"index": 0, "delta": delta, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 13, "completion_tokens": 8, "total_tokens": 21}}
        payload = ("data: " + json.dumps(msg) + "\n\ndata: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def configure(port):
    # The stock CLI requires HTTPS even for a local LLM. Use a disposable
    # self-signed test certificate trusted only in this child process.
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-days", "1", "-keyout", "key", "-out", "cert", "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1"], check=True, env=dict(os.environ, OPENSSL_CONF="/dev/null"))
    model = dict(apikey="sk-local-test", apibase=f"https://127.0.0.1:{port}/v1", model="fixture", name="openai")
    config = dict(sessions=dict(native_oai_api_config=model), ws_connect="loopback", workspace="/tmp/tasks")
    Path("tasks").mkdir()
    Path("config.json").write_text(json.dumps(config))
    Path("mcp.json").write_text('{"mcpServers":{}}')
    env = dict(os.environ, GA_WS_HOST="127.0.0.1", GA_WS_CONNECT="loopback", GA_WS_TOKEN=secrets.token_hex(32),
               GA_WS_TOOL_PROFILE="restricted", GA_WS_EMBED_SCHEDULER="0", GA_MCP_CONFIG_PATH="/tmp/mcp.json",
               GA_CONFIG_PATH="/tmp/config.json", NODE_EXTRA_CA_CERTS="/tmp/cert")
    for key in ("GA_USER_DATA_DIR", "GA_WRITABLE_ROOT", "GA_STATE_DIR", "GA_MEMORY_DIR"):
        env[key] = "/tmp/user/" + key.lower()
        Path(env[key]).mkdir(parents=True)
    return env


def wait(predicate):
    for _ in range(500):
        QTest.qWait(10)
        if predicate():
            return
    raise AssertionError("Gateway timed out")


def exercise(port, token):
    app = QCoreApplication([])
    ui = QObject(app)
    ui.account_store = AccountSessionStore(Path("/tmp/account"))
    g = Gateway(ui)
    assert g.open(port, token, True), g.notice
    wait(lambda: g.ready)
    for count in (1, 2):
        assert g.send(g.current, f"第 {count} 轮回环测试")
        wait(lambda: not g.busy)
        assert g.messages[-1]["text"] == "本机回复"
        assert len(g.messages) == count * 2 and g.tokens == count * 21
    g.create()
    assert g.send(g.current, "停止测试")
    g.cancel(g.current)
    QTest.qWait(550)
    assert not g.busy and len(g.messages) == 1
    g.close()
    assert not g.messages
    print("PASS: isolated GenericAgent, local HTTPS streaming, two turns and scoped cancellation")


def main():
    if (Path.cwd() != Path("/tmp") or Path(__file__) != Path("/probe.py")
            or {name for _, name in socket.if_nameindex()} != {"lo"}):
        raise RuntimeError("run only in the isolated test namespace")
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model) as srv:
        env = configure(srv.server_port)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("cert", "key")
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cmd = ["node", "/agent/dist/cli.js", "--ws", "--ws-host", "127.0.0.1", "--ws-port", "0",
               "--workspace", "/tmp/tasks"]
        with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as agent:
            try:
                for line in agent.stdout:
                    match = re.search(r"gateway at ws://127\.0\.0\.1:(\d+)", line)
                    if match:
                        drain = threading.Thread(target=lambda: agent.stdout.read(), daemon=True)
                        drain.start()
                        exercise(match[1], env["GA_WS_TOKEN"])
                        break
                else:
                    raise RuntimeError("CLI did not report its loopback address")
            finally:
                agent.terminate()
                agent.wait(timeout=4)
                srv.shutdown()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Native remote signaling worker; all slow I/O stays outside the GUI thread."""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import queue
import sys
import threading
import time

from native_backend import NativePaths
from oppo_account import AccountSessionStore
from remote_cloud import CloudConfig, RemoteCloudClient, compact_json, decode_forward, private_json
from remote_control import RemoteSettingsStore
from remote_protocol import ProtocolError
from remote_session import ReceiverSession
from websockets.sync.client import connect


class Worker:
    def __init__(self, paths):
        self.paths = paths
        self.settings_store = RemoteSettingsStore(paths.config)
        self.account_store = AccountSessionStore(paths.config)
        self.receiver = ReceiverSession(history_path=paths.config / "remote-history.json")
        self.actions = queue.Queue(maxsize=64)
        self.shutdown = False
        self.connection = None
        self.registration = {}
        self.account_revision = None

    def publish(self, status, message="", *, busy=False):
        state = {"event": "state", "status": status, "message": message,
                 "busy": busy, "ready": self.receiver.ready and self.receiver.enabled,
                 "active": self.receiver.active, "peer_name": self.receiver.peer_name,
                 "device_code": self.registration.get("device_code", ""),
                 "history": self.receiver.history()}
        private_json(self.paths.runtime / "oplus-connectd-remote.json", state)
        print(compact_json(state), flush=True)

    def stdin_reader(self):
        for line in sys.stdin:
            try:
                if len(line) > 4096:
                    continue
                request = json.loads(line)
                if request.get("action") in ("reload", "shutdown", "disconnect", "clear_history"):
                    self.actions.put(request["action"], timeout=1)
            except (ValueError, AttributeError, queue.Full):
                continue
        try:
            self.actions.put("shutdown", timeout=1)
        except queue.Full:
            self.shutdown = True

    def action(self):
        try:
            action = self.actions.get_nowait()
        except queue.Empty:
            return ""
        if action == "shutdown":
            self.shutdown = True
        if action in ("shutdown", "reload", "disconnect"):
            self.receiver.stop()
        if action == "clear_history":
            self.receiver.clear_history()
        return action

    def revision(self):
        try:
            return self.account_store.session_path.stat().st_mtime_ns
        except OSError:
            return None

    def prepare(self):
        settings = self.settings_store.load()
        self.receiver.enabled = settings["enabled"]
        if not self.receiver.enabled:
            return None
        account = self.account_store.load_session()
        if self.account_store.is_expired(account):
            account = None
        if not account and not settings["allow_password"]:
            self.publish("login_required", "请先登录 OPPO 账号")
            return None
        config = CloudConfig.from_official_package(Path(__file__).resolve().parents[1])
        self.publish("connecting", busy=True)
        client = RemoteCloudClient(config)
        identity_path = self.paths.config / "remote-identity.json"
        try:
            identity = json.loads(identity_path.read_text())
            if not isinstance(identity, dict):
                raise ValueError("identity")
        except (ValueError, OSError):
            identity = {}
        local_id = (self.paths.config / "device-id.txt").read_text().strip()
        if len(local_id) != 12 or any(c not in "0123456789abcdefABCDEF" for c in local_id):
            raise ProtocolError("invalid native local device identity")
        import socket
        self.registration = client.bootstrap(settings, identity, account, local_device_id=local_id,
                                             computer_name=socket.gethostname(),
                                             receiver_ready=self.receiver.ready)
        private_json(identity_path, identity)
        self.receiver.remote_id = self.registration["remote_id"]
        self.receiver.registration = self.registration
        self.account_revision = self.revision()
        return client

    def connected(self, client):
        url, key = client.websocket(self.registration)
        # URL contains account material; it never enters a log or exception.
        with connect(url, open_timeout=15, close_timeout=2, max_size=2 * 1024 * 1024) as connection:
            self.connection = connection
            self.publish("ready" if self.receiver.ready else "unavailable",
                         "" if self.receiver.ready else "暂时无法接受远控连接")
            last_heartbeat = time.monotonic()
            last_ack = last_heartbeat
            while not self.shutdown:
                action = self.action()
                if action in ("shutdown", "reload"):
                    return
                if action:
                    self.publish("active" if self.receiver.active else "ready" if self.receiver.ready else "unavailable",
                                 "" if self.receiver.ready else "暂时无法接受远控连接")
                if self.revision() != self.account_revision:
                    return
                now = time.monotonic()
                if now - last_heartbeat >= 7:
                    connection.send("healthy")
                    last_heartbeat = now
                if now - last_ack > 21:
                    raise TimeoutError("cloud heartbeat timeout")
                try:
                    raw = connection.recv(timeout=.5)
                except TimeoutError:
                    continue
                if raw in ("healthy", "HEALTHY"):
                    last_ack = time.monotonic()
                    continue
                try:
                    plain = json.loads(raw)
                    if isinstance(plain, dict) and (plain.get("command") == "HEALTHY"
                            or plain.get("type") == "HEALTHY"
                            or plain.get("Type") == 1 and plain.get("Parameters") == ["alive"]):
                        last_ack = time.monotonic()
                        continue
                    kind, message_id, command = decode_forward(raw, key)
                    if kind not in ("FORWARD_DATA", "NOTIFY_DATA"):
                        continue
                    reply = self.receiver.command(command, message_id)
                    encrypted, _ = client.crypto.envelope(reply, key=key, include_realkey=True)
                    connection.send(compact_json(encrypted))
                    self.publish("active" if self.receiver.active else "ready" if self.receiver.ready else "unavailable",
                                 "" if self.receiver.ready else "暂时无法接受远控连接")
                except (ProtocolError, ValueError, TypeError):
                    print("RejectedInvalidRemoteCommand", file=sys.stderr, flush=True)

    def run(self):
        threading.Thread(target=self.stdin_reader, daemon=True).start()
        attempt = 0
        try:
            while not self.shutdown:
                self.action()
                if self.shutdown:
                    break
                try:
                    client = self.prepare()
                    if client is None:
                        break
                    self.connected(client)
                    attempt = 0
                except Exception as error:
                    # Exception strings from HTTP/WS can include auth URLs.
                    print(type(error).__name__ + ": RemoteWorkerOperationFailed", file=sys.stderr, flush=True)
                    self.publish("error", "无法连接远控服务，请检查网络后重试")
                    attempt += 1
                finally:
                    self.connection = None
                    self.receiver.stop()
                deadline = time.monotonic() + min(30, 2 ** min(attempt, 5))
                while not self.shutdown and time.monotonic() < deadline:
                    if self.action() == "reload":
                        break
                    time.sleep(.1)
        finally:
            self.receiver.stop()
            self.publish("disabled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅离线读取配置并检查协议边界")
    args = parser.parse_args()
    paths = NativePaths.default()
    paths.prepare()
    if args.check:
        config = CloudConfig.from_official_package(Path(__file__).resolve().parents[1])
        from remote_session import SdkSessionBoundary
        print(compact_json({"configuration": True, "receiver_ready": False,
                            "missing": list(SdkSessionBoundary.missing),
                            "available_protocols": ["oray-v3", "oray-v3-handshake", "oray-legacy-reliable",
                                                    "private-kcp-20", "sdk-business-20", "sdk-udp-registration",
                                                    "sdk-register-and-route", "sdk-desktop-plugin-handshake",
                                                    "desktop-h264-legacy", "desktop-vpx-h264",
                                                    "desktop-frame-feedback"],
                            "network_requests": 0}))
        return
    Worker(paths).run()


if __name__ == "__main__":
    main()

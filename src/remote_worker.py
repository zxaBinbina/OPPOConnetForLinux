#!/usr/bin/env python3
"""Native remote signaling worker; all slow I/O stays outside the GUI thread."""
from __future__ import annotations

from pathlib import Path
from collections import Counter
import argparse
import json
import queue
import sys
import threading
import time

from native_backend import NativePaths, detect_interfaces
from oppo_account import AccountSessionStore
from remote_capture import NativeDesktopCapture
from remote_cloud import CloudConfig, RemoteCloudClient, compact_json, decode_forward, private_json
from remote_control import RemoteSettingsStore
from remote_protocol import ProtocolError
from remote_sdk_backend import SdkReceiverBackend
from remote_sdk_sound import MonitorAudio
from remote_session import ReceiverSession, START_COMMANDS, STOP_COMMANDS
from websockets.sync.client import connect


class Worker:
    def __init__(self, paths):
        self.paths = paths
        self.settings_store = RemoteSettingsStore(paths.config)
        self.account_store = AccountSessionStore(paths.config)
        self.sdk = SdkReceiverBackend(
            lambda: NativeDesktopCapture(paths), downloads=paths.downloads,
            sound_capture_factory=MonitorAudio if MonitorAudio.available() else None)
        self.receiver = ReceiverSession(backend=self.sdk, history_path=paths.config / "remote-history.json")
        self.actions = queue.Queue(maxsize=64)
        self.shutdown = False
        self.connection = None
        self.registration = {}
        self.account_revision = None
        self.stage = "idle"
        self.last_failure = ""
        self.cloud_events = Counter()

    def publish(self, status, message="", *, busy=False):
        state = {"event": "state", "status": status, "message": message,
                 "busy": busy, "ready": (status not in ("disabled", "error", "login_required")
                                          and self.receiver.ready and self.receiver.enabled),
                 "active": self.sdk.active, "peer_name": self.receiver.peer_name,
                 "device_code": self.registration.get("device_code", ""),
                 "history": self.receiver.history(),
                 "connection_stage": self.stage, "last_connection_failure": self.last_failure,
                 "remote_events": dict(self.cloud_events + self.sdk.events)}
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
            self.receiver.stop(terminal=action == "disconnect")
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
        self.stage = "cloud-registration"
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

    def register_sdk(self):
        self.stage = "sdk-registration"
        self.sdk.open(self.registration, lan_addresses=tuple(item.address for item in detect_interfaces()))
        timeout = time.monotonic() + 35
        while not self.sdk.ready:
            if self.shutdown or self.action() in ("reload", "shutdown") or self.revision() != self.account_revision:
                return False
            if time.monotonic() >= timeout:
                raise TimeoutError("SDK registration did not provide a usable route")
            self.sdk.pump()
            time.sleep(.015)
        return True

    def connected(self, client):
        if not self.register_sdk():
            return
        url, key = client.websocket(self.registration)
        self.stage = "cloud-websocket"
        # URL contains account material; it never enters a log or exception.
        with connect(url, open_timeout=15, close_timeout=2, max_size=2 * 1024 * 1024) as connection:
            self.connection = connection
            self.stage = "cloud-availability"
            client.set_receiver_ready(True)
            self.stage = "online"
            self.last_failure = ""
            self.publish("ready")
            last_heartbeat = time.monotonic()
            was_active = False
            while not self.shutdown:
                action = self.action()
                if action in ("shutdown", "reload"):
                    return
                if self.revision() != self.account_revision:
                    return
                self.stage = "sdk-control"
                events_before = self.sdk.events.total()
                self.sdk.pump()
                self.stage = "online"
                if self.receiver.active and not self.sdk.request_pending:
                    self.receiver.stop(record=was_active, terminal=was_active)
                    action = "ended"
                if not self.sdk.ready and not self.sdk.active:
                    return
                if action or was_active != self.sdk.active or events_before != self.sdk.events.total():
                    self.publish("active" if self.sdk.active else "connecting" if self.sdk.request_pending else "ready")
                was_active = self.sdk.active
                now = time.monotonic()
                if now - last_heartbeat >= 7:
                    connection.send("healthy")
                    last_heartbeat = now
                try:
                    self.stage = "cloud-websocket"
                    raw = connection.recv(timeout=.015 if self.sdk.request_pending else .1)
                except TimeoutError:
                    continue
                self.stage = "online"
                if raw in ("healthy", "HEALTHY"):
                    continue
                try:
                    plain = json.loads(raw)
                    if isinstance(plain, dict) and (plain.get("command") == "HEALTHY"
                            or plain.get("type") == "HEALTHY"
                            or plain.get("Type") == 1 and plain.get("Parameters") == ["alive"]):
                        continue
                    kind, message_id, command = decode_forward(raw, key)
                    if kind not in ("FORWARD_DATA", "NOTIFY_DATA"):
                        continue
                    if str(command.get("command")) in START_COMMANDS and (
                            kind != "FORWARD_DATA"):
                        continue
                    if str(command.get("command")) in START_COMMANDS:
                        self.cloud_events["desktop_command"] += 1
                    elif str(command.get("command")) in STOP_COMMANDS:
                        self.cloud_events["desktop_stop_command"] += 1
                    reply = self.receiver.command(command, message_id)
                    if str(command.get("command")) in START_COMMANDS:
                        self.cloud_events["desktop_reply_" + reply["clientCode"]] += 1
                    encrypted, _ = client.crypto.envelope(reply, key=key, include_realkey=True)
                    connection.send(compact_json(encrypted))
                    self.publish("active" if self.sdk.active else "connecting" if self.sdk.request_pending else "ready")
                except (ProtocolError, ValueError, TypeError):
                    self.cloud_events["cloud_message_rejected"] += 1
                    print("RejectedInvalidRemoteCommand", file=sys.stderr, flush=True)

    def run(self):
        threading.Thread(target=self.stdin_reader, daemon=True).start()
        attempt = 0
        try:
            while not self.shutdown:
                self.action()
                if self.shutdown:
                    break
                client = None
                try:
                    client = self.prepare()
                    if client is None:
                        break
                    self.connected(client)
                    attempt = 0
                except Exception as error:
                    # Exception strings from HTTP/WS can include auth URLs.
                    self.last_failure = self.stage + "/" + type(error).__name__
                    if self.stage.startswith("sdk-") and self.sdk.control and self.sdk.control.failure:
                        self.last_failure += "/" + self.sdk.control.failure
                    self.cloud_events["worker_failure_" + self.last_failure.replace("/", "_")] += 1
                    print(self.last_failure, file=sys.stderr, flush=True)
                    message = ("远控传输连接已断开，正在重试" if self.stage.startswith("sdk-")
                               else "远控云服务连接中断，正在重试")
                    self.publish("error", message)
                    attempt += 1
                finally:
                    self.connection = None
                    try:
                        self.receiver.stop(record=self.sdk.active)
                    finally:
                        self.sdk.close()
                        if client is not None:
                            try:
                                client.set_receiver_ready(False)
                            except Exception:
                                print("RemoteReceiverStatusUpdateFailed", file=sys.stderr, flush=True)
                deadline = time.monotonic() + min(30, 2 ** min(attempt, 5))
                while not self.shutdown and time.monotonic() < deadline:
                    if self.action() == "reload":
                        break
                    time.sleep(.1)
        finally:
            try:
                self.receiver.stop(record=self.sdk.active)
            finally:
                self.sdk.close()
            self.publish("disabled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅离线读取配置并检查协议边界")
    args = parser.parse_args()
    paths = NativePaths.default()
    paths.prepare()
    if args.check:
        CloudConfig.from_official_package(Path(__file__).resolve().parents[1])
        print(compact_json({"configuration": True, "receiver_ready": False,
                            "pending_live_validation": ["sustained desktop video and input", "transport fallback"],
                            "missing": ["full desktop codec negotiation", "ORTC business signaling"],
                            "available_protocols": ["oray-v3", "oray-v3-handshake", "oray-legacy-reliable",
                                                    "private-kcp-20", "sdk-business-20", "sdk-udp-registration",
                                                    "sdk-register-and-route", "sdk-desktop-plugin-handshake",
                                                    "sdk-tls-relay",
                                                    "desktop-h264-legacy", "desktop-vpx-h264",
                                                    "desktop-frame-feedback"],
                            "network_requests": 0}))
        return
    Worker(paths).run()


if __name__ == "__main__":
    main()

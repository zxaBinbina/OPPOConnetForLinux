#!/usr/bin/env python3
"""Native remote signaling worker; all slow I/O stays outside the GUI thread."""
from __future__ import annotations

from pathlib import Path
from collections import Counter
import argparse
import asyncio
import json
import queue
import secrets
import sys
import threading
import time

# Use the project dependencies even on systems that already provide only a
# subset of them (e.g. cryptography but no websockets.asyncio or Pillow).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "work/remote-python"))

from native_backend import NativePaths, detect_interfaces
from oppo_account import AccountSessionStore
from remote_capture import NativeDesktopCapture
from remote_cloud import (MAX_CLOUD_MESSAGE, CloudConfig, RemoteCloudClient, compact_json,
                          decode_forward, private_json, response_message)
from remote_control import RemoteSettingsStore
from remote_clipboard import LinuxClipboard
from remote_desktop_services import DesktopServices, lock_action
from remote_privacy import RemotePrivacy
from remote_protocol import ProtocolError
from remote_sdk_backend import SdkReceiverBackend
from remote_sdk_sound import MonitorAudio
from remote_library import BROWSE_COMMANDS, BrowseQueue
from remote_session import ReceiverSession, START_COMMANDS, STOP_COMMANDS
from direct_websocket import direct_connection


class Worker:
    def __init__(self, paths):
        self.paths = paths
        self.settings_store = RemoteSettingsStore(paths.config)
        self.account_store = AccountSessionStore(paths.config)
        self.sdk = SdkReceiverBackend(
            lambda: NativeDesktopCapture(paths), downloads=paths.current_downloads,
            sound_capture_factory=MonitorAudio if MonitorAudio.available() else None)
        self.receiver = ReceiverSession(backend=self.sdk, history_path=paths.config / "remote-history.json")
        self.actions = queue.Queue(maxsize=64)
        self.shutdown = False
        self.registration = {}
        self.account_revision = None
        self.stage = "idle"
        self.last_failure = ""
        self.cloud_events = Counter()
        self.session = ""
        self.last_transfer = {}
        self.last_progress = 0.0
        self.browsing = BrowseQueue()

    def enqueue_browse(self, message_id, action, body):
        return self.browsing.submit(self.session, self.sdk.library, message_id, action, body)

    def browse_replies(self):
        library = self.sdk.library if self.receiver.active and self.sdk.can_transfer() else None
        for message_id, code, result in self.browsing.ready(self.session, library):
            yield response_message(message_id, self.receiver.remote_id, code=code,
                                   message="success" if code == "200" else "File request unavailable", body=result)

    def publish(self, status, message="", *, busy=False):
        state = {"event": "state", "status": status, "message": message,
                 "busy": busy, "ready": (status not in ("disabled", "error", "login_required")
                                          and self.receiver.ready and self.receiver.enabled),
                 "active": self.sdk.active, "peer_name": self.receiver.peer_name,
                 "files_ready": self.sdk.active and self.sdk.can_transfer(), "file_only": self.sdk.file_only,
                 "session": self.session if self.sdk.active else "", "transfer": self.sdk.sender.status(),
                 "incoming": self.sdk.incoming_status(),
                 "clipboard_interval": self.sdk.clipboard_interval(),
                 "device_code": self.registration.get("device_code", ""),
                 "history": self.receiver.history(),
                 "connection_stage": self.stage, "last_connection_failure": self.last_failure,
                 "remote_events": dict(self.cloud_events + self.sdk.events)}
        private_json(self.paths.runtime / "oplus-connectd-remote.json", state)
        print(compact_json(state), flush=True)

    def stdin_reader(self):
        for line in sys.stdin:
            try:
                if len(line) > 65536:
                    continue
                request = json.loads(line)
                if request.get("action") in ("reload", "shutdown", "disconnect", "clear_history"):
                    self.actions.put(request["action"], timeout=1)
                elif request.get("action") in ("send_files", "cancel_send", "cancel_receive",
                                                "send_clipboard", "copy_received"):
                    self.actions.put(request, timeout=1)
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
        if isinstance(action, dict):
            if not self.sdk.active or not self.session or self.session != action.get("session"):
                print(compact_json({"event": "message", "message": "远控会话已更换，请重新选择文件"}), flush=True)
                return ""
            if action.get("action") == "cancel_send":
                if action.get("task") == self.sdk.sender.task:
                    self.sdk.sender.cancel()
            elif action.get("action") == "cancel_receive":
                self.sdk.cancel_receive(action.get("token"))
            elif action.get("action") in ("send_clipboard", "copy_received"):
                try:
                    interval = self.sdk.clipboard_interval()
                    if not interval or interval != action.get("interval"):
                        raise ValueError()
                    if action["action"] == "send_clipboard":
                        self.sdk.offer_files(action.get("files"), interval=interval, identities=action.get("identities"))
                    else:
                        token = action.get("token")
                        saved = self.sdk.clipboard_files(token, interval)
                        print(compact_json(dict(event="received_files", session=self.session,
                                                interval=interval, token=token, files=saved)), flush=True)
                except (ValueError, OSError):
                    print(compact_json({"event": "message", "message": "剪贴板或文件状态已改变，请重试"}), flush=True)
            else:
                try:
                    self.sdk.offer_files(action.get("files"))
                except (ValueError, OSError):
                    print(compact_json({"event": "message", "message": "无法发送，请检查文件、大小和连接状态"}), flush=True)
            return "file"
        if action == "shutdown":
            self.shutdown = True
        if action in ("shutdown", "reload", "disconnect"):
            self.receiver.stop(terminal=action == "disconnect")
        if action == "clear_history":
            self.receiver.clear_history()
        return action

    def revision(self):
        try:
            state = self.account_store.session_path.stat()
            return state.st_dev, state.st_ino, state.st_mtime_ns, state.st_size
        except OSError:
            return None

    def prepare(self):
        settings = self.settings_store.load()
        self.sdk.share_directory = settings["share_directory"]
        self.sdk.share_identity = settings["share_identity"]
        self.sdk.services_factory = lambda: DesktopServices(
            privacy=RemotePrivacy() if settings["privacy_screen"] else None,
            clipboard=LinuxClipboard(self.paths.runtime) if settings["clipboard"] else None,
            unlock_prompt=settings["unlock_prompt"], lock_after_end=settings["lock_after_end"])
        self.receiver.enabled = settings["enabled"]
        if not self.receiver.enabled:
            return None
        self.account_revision = self.revision()
        account = self.account_store.load_session()
        if self.revision() != self.account_revision:
            raise ProtocolError("account changed during load")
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
        return client

    def interrupted(self):
        return (self.shutdown or self.revision() != self.account_revision
                or self.action() in ("shutdown", "reload"))

    def register_sdk(self):
        if self.interrupted():
            return False
        self.stage = "sdk-registration"
        self.sdk.open(self.registration, lan_addresses=tuple(item.address for item in detect_interfaces()))
        timeout = time.monotonic() + 35
        while not self.sdk.ready:
            if self.interrupted():
                return False
            if time.monotonic() >= timeout:
                raise TimeoutError("SDK registration did not provide a usable route")
            self.sdk.pump()
            time.sleep(.015)
        return True

    def connected(self, client):
        if not self.register_sdk() or self.interrupted():
            return
        url, key = client.websocket(self.registration)
        self.stage = "cloud-websocket"
        asyncio.run(self._signal(client, url, key))

    async def _dial(self, url):
        # The socket and TLS handshake belong to the same event loop. Do
        # not advertise availability if the user stopped during the handshake.
        opening = asyncio.ensure_future(direct_connection(
            url, proxy=None, open_timeout=15, close_timeout=2, max_size=MAX_CLOUD_MESSAGE,
            max_queue=16, ping_interval=20, ping_timeout=20))
        try:
            while not opening.done():
                done, _ = await asyncio.wait({opening}, timeout=.05)
                if not done and self.interrupted():
                    return None
            return opening.result()
        finally:
            if not opening.done():
                opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)

    async def _send(self, connection, message):
        self.stage = "cloud-websocket"
        await asyncio.wait_for(connection.send(message), timeout=5)
        self.stage = "online"

    async def _signal(self, client, url, key):
        connection = await self._dial(url)
        if connection is None:
            return
        try:
            if self.interrupted():
                return
            self.stage = "cloud-availability"
            client.set_receiver_ready(True)
            if self.interrupted():
                return
            self.stage = "online"
            self.last_failure = ""
            self.publish("ready")
            last_heartbeat = time.monotonic()
            was_active = False
            while not self.shutdown:
                if self.revision() != self.account_revision:
                    return
                action = self.action()
                if action in ("shutdown", "reload"):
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
                if was_active != self.sdk.active:
                    self.session = secrets.token_hex(16) if self.sdk.active else ""
                for reply in self.browse_replies():
                    encrypted, _ = client.crypto.envelope(reply, key=key, include_realkey=True)
                    await self._send(connection, compact_json(encrypted))
                transfer = (self.sdk.sender.status(), self.sdk.incoming_status(), self.sdk.clipboard_interval())
                progress = transfer != self.last_transfer and time.monotonic() - self.last_progress >= .25
                if action or progress or was_active != self.sdk.active or events_before != self.sdk.events.total():
                    self.last_progress = time.monotonic()
                    self.last_transfer = transfer
                    self.publish("active" if self.sdk.active else "connecting" if self.sdk.request_pending else "ready")
                was_active = self.sdk.active
                now = time.monotonic()
                if now - last_heartbeat >= 7:
                    await self._send(connection, "healthy")
                    last_heartbeat = now
                try:
                    self.stage = "cloud-websocket"
                    raw = await asyncio.wait_for(connection.recv(), .015 if self.sdk.request_pending else .1)
                except asyncio.TimeoutError:
                    continue
                # A disconnect queued while waiting takes priority over a
                # simultaneously arriving request from the old connection.
                if self.shutdown or self.revision() != self.account_revision:
                    return
                control = self.action()
                if control in ("shutdown", "reload"):
                    return
                if control == "disconnect":
                    self.publish("ready")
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
                    if (kind != "FORWARD_DATA" and (lock_action(command)
                            or str(command.get("command")) in START_COMMANDS
                            or str(command.get("command")) in BROWSE_COMMANDS)):
                        continue
                    if str(command.get("command")) in START_COMMANDS:
                        self.cloud_events["desktop_command"] += 1
                    elif str(command.get("command")) in STOP_COMMANDS:
                        self.cloud_events["desktop_stop_command"] += 1
                    reply = self.receiver.command(command, message_id, enqueue_browse=self.enqueue_browse)
                    if reply is None:
                        continue
                    if str(command.get("command")) in START_COMMANDS:
                        self.cloud_events["desktop_reply_" + reply["clientCode"]] += 1
                    encrypted, _ = client.crypto.envelope(reply, key=key, include_realkey=True)
                    await self._send(connection, compact_json(encrypted))
                    self.publish("active" if self.sdk.active else "connecting" if self.sdk.request_pending else "ready")
                except (ProtocolError, ValueError, TypeError):
                    self.cloud_events["cloud_message_rejected"] += 1
                    print("RejectedInvalidRemoteCommand", file=sys.stderr, flush=True)
        finally:
            await connection.close()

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
                    self.session = ""
                    list(self.browsing.ready("", None))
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
            self.browsing.close()
            try:
                self.receiver.stop(record=self.sdk.active)
            finally:
                self.sdk.close()
            self.publish("disabled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅离线读取配置并检查协议边界")
    args = parser.parse_args()
    if args.check:
        CloudConfig.from_official_package(Path(__file__).resolve().parents[1])
        print(compact_json({"configuration": True, "receiver_ready": False,
                            "pending_live_validation": ["sustained desktop video and input", "transport fallback",
                                                       "file browsing and transfer", "text clipboard",
                                                       "screen lock status and prompt", "stream profile changes",
                                                       "KWin 6.8 privacy effect with a physical monitor"],
                            "missing": ["VP8 slices and AV1", "ORTC business signaling",
                                        "one-key unlock"],
                            "available_protocols": ["oray-v3", "oray-v3-handshake", "oray-legacy-reliable",
                                                    "private-kcp-20", "sdk-business-20", "sdk-udp-registration",
                                                    "sdk-register-and-route", "sdk-desktop-plugin-handshake",
                                                    "sdk-tls-relay",
                                                    "desktop-h264-legacy", "desktop-vpx-h264",
                                                    "desktop-vp8", "desktop-vp9", "desktop-vpx-h265",
                                                    "desktop-size-limit", "desktop-fps-limit",
                                                    "desktop-frame-feedback", "remote-files-4001-4004",
                                                    "sdk-file-transfer", "clipboard-text-v1-v2",
                                                    "screen-lock-status", "kwin-privacy-optional"],
                            "network_requests": 0}))
        return
    paths = NativePaths.default()
    paths.prepare()
    Worker(paths).run()


if __name__ == "__main__":
    main()

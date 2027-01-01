"""Remote receiver command/state management, independent of cloud transport."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import time

from remote_cloud import private_json, response_message
from remote_desktop_services import lock_action, lock_result
from remote_protocol import ProtocolError
from remote_library import BROWSE_COMMANDS

START_COMMANDS = {"9001": 1, "9002": 2, "9005": 5, "1001": 5}
STOP_COMMANDS = {"9003": 3, "9004": 4, "9006": 6, "1002": 6,
                 "1004": 6, "1005": 4, "1006": 6}


class ProtocolGap(ProtocolError):
    pass


class SdkSessionBoundary:
    """Production boundary until the Oray and relay connections are supported.

    Cloud SDK bootstrap is not an Oray UDP peer credential. Until a validated
    SDK adapter exists, this boundary opens no network port and grants no input.
    """
    ready = False
    missing = ("Oray control and peer connection lifecycle", "TLS relay and route migration",
               "live SDK session authorization and binding", "desktop codec negotiation",
               "ORTC business signaling")

    def start(self, registration: dict, command: dict, event: int):
        raise ProtocolGap("SDKSessionProfileNotRecovered")

    def stop(self):
        pass


@dataclass
class ReceiverSession:
    backend: object = field(default_factory=SdkSessionBoundary, repr=False)
    history_path: Path | None = None
    enabled: bool = False
    remote_id: str = ""
    registration: dict = field(default_factory=dict, repr=False)
    active: bool = False
    owner: str = ""
    peer_name: str = ""
    _file_peer_name: str = field(default="", repr=False, init=False)
    request_id: str = ""
    started_at: float = 0.0
    _recent: dict = field(default_factory=dict, repr=False)
    _stopped_owner: str = field(default="", repr=False)
    _stopped_at: float = field(default=0.0, repr=False)

    def __post_init__(self):
        if self.active:
            self._file_peer_name = self.peer_name

    @property
    def ready(self):
        return bool(self.backend.ready)

    def history(self) -> list:
        if self.history_path:
            try:
                value = json.loads(self.history_path.read_text())
                if isinstance(value, list):
                    return value[-100:]
            except (OSError, ValueError):
                pass
        return []

    def clear_history(self):
        if self.history_path:
            private_json(self.history_path, [])

    def stop(self, *, record=True, terminal=False):
        try:
            self.backend.stop()
        finally:
            if self.active and terminal:
                self._stopped_owner = self.owner
                self._stopped_at = time.monotonic()
            peer_name, started_at = self.peer_name, self.started_at
            record_disconnect = self.active and record and self.history_path is not None
            if self.request_id in self._recent:
                timestamp, command, _ = self._recent[self.request_id]
                self._recent[self.request_id] = (timestamp, command, response_message(
                    self.request_id, self.remote_id, code="409", message="Remote session ended"))
            self.active = False
            self.owner = self.peer_name = self._file_peer_name = self.request_id = ""
            self.started_at = 0
            if record_disconnect:
                history = self.history()
                history.append({"device_name": peer_name,
                                "connected_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started_at)),
                                "disconnected_at": time.strftime("%Y-%m-%d %H:%M:%S")})
                private_json(self.history_path, history[-100:])

    def command(self, command: dict, message_id: str, *, enqueue_browse=None) -> dict | None:
        if not isinstance(command, dict) or not isinstance(message_id, str) or len(message_id) > 256:
            raise ProtocolError("invalid receiver command")
        now = time.monotonic()
        self._recent = {key: value for key, value in self._recent.items() if now - value[0] < 60}
        # Never cache file contents or a previously authorized directory listing.
        if str(command.get("command")) in BROWSE_COMMANDS or lock_action(command):
            return self._command(command, message_id, enqueue_browse=enqueue_browse)
        if message_id in self._recent:
            old = self._recent[message_id]
            if old[1] != command:
                return response_message(message_id, self.remote_id, code="409", message="messageId conflict")
            return old[2]
        if len(self._recent) >= 256:
            raise ProtocolError("receiver request queue full")
        response = self._command(command, message_id)
        if message_id:
            self._recent[message_id] = (now, command, response)
        return response

    def _command(self, command: dict, message_id: str, *, enqueue_browse=None) -> dict | None:
        def response(code="200", message="success", body=None):
            return response_message(message_id, self.remote_id, code=code, message=message, body=body)
        remote_id = str(command.get("remoteDeviceId") or self.remote_id)
        if remote_id != self.remote_id:
            return response("401", "remoteDeviceId mismatch")
        action = str(command.get("command") or "")
        body = command.get("body") or {}
        if not isinstance(body, dict):
            raise ProtocolError("invalid command body")
        peer = body.get("currentDevice") or {}
        if not isinstance(peer, dict):
            raise ProtocolError("invalid controlling device")
        owner = peer.get("deviceId", "")
        if not isinstance(owner, str) or len(owner) > 256:
            return response("401", "invalid controlling device ID")
        if self.active and owner and owner != self.owner:
            return response("500", "The device is being remotely controlled")
        operation = lock_action(command)
        if operation:
            services = getattr(self.backend, "services", None)
            if (not self.enabled or not self.active or not services or not self.backend.desktop_active
                    or not self.request_id or not self.owner or owner != self.owner
                    or command.get("remoteDeviceId") != self.remote_id):
                return response("403", "Desktop unavailable")
            locked = services.status()
            if operation == "quicklogin" and locked is True:
                services.request_prompt()
            result = lock_result(operation, message_id, locked)
            if result["code"]:
                return response(f"6{result['code']:04}", result["msg"], result)
            return response(body={"isLocked": locked, "isNoPasswordKnown": False})
        if action in BROWSE_COMMANDS:
            # FileCommandRequestHelper only includes the local device name.
            # Bind that fallback to the initial request, never to a later
            # power report (1003) or the generic display label.
            same_peer = (owner == self.owner if owner else
                         "currentDevice" not in body and self._file_peer_name
                         and body.get("deviceName") == self._file_peer_name)
            if (not self.active or not self.enabled or not self.owner or not self.request_id
                    or not hasattr(self.backend, "browse") or command.get("remoteDeviceId") != self.remote_id
                    or not same_peer):
                return response("403", "File sharing unavailable", [])
            if enqueue_browse is not None:
                if not self.backend.library or not self.backend.can_transfer():
                    return response("403", "File sharing unavailable", [])
                if not enqueue_browse(message_id, action, body):
                    return response("429", "File request queue full", [])
                return None
            code, result = self.backend.browse(action, body)
            return response(code, "success" if code == "200" else "File request unavailable", result)
        if action in START_COMMANDS:
            if not self.enabled or not self.ready:
                return response("80009", "Remote control service unavailable")
            if self.active:
                return response("409", "remote session already active")
            if not owner:
                return response("401", "missing controlling device ID")
            try:
                result = self.backend.start(self.registration, command, START_COMMANDS[action])
                if result is not None and not isinstance(result, dict):
                    raise ProtocolError("invalid SDK session response")
                success = response(body=result)
            except ProtocolGap:
                self.stop(record=False)
                return response("80009", "Remote control service unavailable")
            except Exception:
                self.stop(record=False)
                return response("500", "Remote control session failed")
            name = peer.get("deviceName")
            self._file_peer_name = name if isinstance(name, str) and name.strip() and len(name) <= 128 else ""
            self.owner, self.peer_name = owner, self._file_peer_name or "手机"
            self._stopped_owner = ""
            self.request_id, self.started_at, self.active = message_id, time.time(), True
            return success
        if action in STOP_COMMANDS:
            self.stop(terminal=True)
            return response()
        if action == "1003":
            if self.active and owner and owner == self.owner and isinstance(body.get("deviceName"), str):
                self.peer_name = body["deviceName"][:128]
            return response()
        if action == "2050":
            stopped = bool(not self.active and self._stopped_owner
                           and (not owner or owner == self._stopped_owner)
                           and time.monotonic() - self._stopped_at < 60)
            return response(body={"isActiveDisconnect": stopped})
        if action == "PROB":
            return response(body={"isActive": self.active})
        return response("404", "command not found")

"""Bounded IPC to the native, explicitly authorized desktop media process."""
from __future__ import annotations
import base64
import json
import queue
import subprocess
import threading

from remote_input import InputDispatcher
from remote_protocol import DesktopMessage, ProtocolError


class NativeDesktopCapture:
    def __init__(self, paths):
        self.paths = paths
        self.process = None
        self.thread = None
        self.frames = queue.Queue(maxsize=1)
        self.started = threading.Event()
        self.info = {}
        self.error = ""
        self.closing = False
        self.input = InputDispatcher(self._input)

    def _send(self, command):
        if not self.process or not self.process.stdin or self.process.poll() is not None:
            raise ProtocolError("native desktop worker is not running")
        self.process.stdin.write((json.dumps(command, separators=(",", ":")) + "\n").encode())
        self.process.stdin.flush()

    def _input(self, operation):
        self._send({"action": "input", **operation})

    def start(self, *, authorized: bool, fps=30, bitrate=4000, timeout=30):
        if not authorized:
            raise ProtocolError("SDK session authorization required before desktop capture")
        if self.process is not None or not 1 <= fps <= 60 or not 256 <= bitrate <= 20000:
            raise ProtocolError("invalid desktop capture state or settings")
        self.process = subprocess.Popen([str(self.paths.binary), "--remote-media"],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=self.paths.environment())
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()
        self._send({"action": "start", "fps": fps, "bitrate": bitrate})
        if not self.started.wait(timeout) or self.error or not self.info:
            self.close()
            raise ProtocolError(self.error or "desktop authorization/capture timed out")
        self.input.authorize(self.info["logical_width"], self.info["logical_height"])
        return self.info

    def _read(self):
        try:
            while self.process and self.process.stdout and not self.closing:
                line = self.process.stdout.readline(3 * 1024 * 1024 + 1)
                if not line:
                    break
                if len(line) > 3 * 1024 * 1024:
                    raise ProtocolError("native media IPC frame too large")
                event = json.loads(line)
                if event.get("event") == "started":
                    if any(not isinstance(event.get(key), int) or not 1 <= event[key] <= 16384
                           for key in ("width", "height", "logical_width", "logical_height")):
                        raise ProtocolError("invalid native capture geometry")
                    if int(event.get("devices", 0)) & 3 != 3:
                        raise ProtocolError("native capture did not grant keyboard and pointer")
                    self.info = {key: event[key] for key in
                                 ("width", "height", "logical_width", "logical_height", "devices")}
                    self.started.set()
                elif event.get("event") == "frame":
                    frame = {key: event.get(key) for key in ("codec", "width", "height", "pts_ns")}
                    frame["data"] = base64.b64decode(event["data"], validate=True)
                    if event.get("codec") != "h264" or len(frame["data"]) > 2 * 1024 * 1024:
                        raise ProtocolError("unsupported native media frame")
                    try:
                        self.frames.get_nowait()
                    except queue.Empty:
                        pass
                    self.frames.put_nowait(frame)
                elif event.get("event") == "error":
                    raise ProtocolError("native desktop capture/input failed")
                elif event.get("event") == "stopped":
                    break
        except (OSError, ValueError, KeyError, TypeError, queue.Full):
            self.error = "native desktop capture/input failed"
        finally:
            if not self.closing:
                self.error = self.error or "native desktop capture ended"
                self.input.authorized = False
            self.started.set()

    def dispatch(self, message: DesktopMessage):
        if self.error:
            raise ProtocolError(self.error)
        return self.input.dispatch(message)

    def next_frame(self, timeout=.1):
        if self.error:
            raise ProtocolError(self.error)
        try:
            return self.frames.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self):
        self.closing = True
        try:
            self.input.release()
            if self.process and self.process.poll() is None:
                self._send({"action": "stop"})
                self._send({"action": "shutdown"})
        except (OSError, ProtocolError):
            pass
        finally:
            if self.process:
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=1)
                for stream in (self.process.stdin, self.process.stdout):
                    if stream:
                        stream.close()
            if self.thread and self.thread is not threading.current_thread():
                self.thread.join(timeout=1)
            self.process = None

"""Bounded IPC to the native, explicitly authorized desktop media process."""
from __future__ import annotations
import base64
import json
import os
import queue
import subprocess
import threading

from remote_input import InputDispatcher, keyboard_indicator
from remote_desktop_controls import VideoProfile
from remote_media_protocol import validate_video_payload
from remote_protocol import DesktopMessage, ProtocolError


class NativeDesktopCapture:
    def __init__(self, paths):
        self.paths = paths
        self.process = None
        self.thread = None
        # Backpressure keeps encoded reference frames in order.
        self.frames = queue.Queue(maxsize=4)
        self.started = threading.Event()
        self.failed = threading.Event()
        self.state_lock = threading.RLock()
        self.send_lock = threading.Lock()
        self.info = {}
        self.error = ""
        self.failure_reason = ""
        self.denied_actions = 0
        self.screen_change = None
        self.screen_result = None
        self.video_change = None
        self.profile = VideoProfile()
        self.closing = False
        kde = 'KDE' in os.environ.get('XDG_CURRENT_DESKTOP', '').upper().split(':')
        self.input = InputDispatcher(self._input, system_action=self.system_action if kde else None,
                                     toggle_state=keyboard_indicator)

    def _send(self, command):
        data = (json.dumps(command, separators=(",", ":")) + "\n").encode()
        if len(data) > 4097:
            raise ProtocolError("native desktop IPC command too large")
        with self.send_lock:
            if not self.process or not self.process.stdin or self.process.poll() is not None:
                raise ProtocolError("native desktop worker is not running")
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def _input(self, operation):
        self._send({"action": "input", **operation})

    def release_input(self):
        self.input.release(preserve_pointer_options=True)
        self.input.authorize(self.info['logical_width'], self.info['logical_height'])

    def system_action(self, name):
        self._send({'action': 'desktop_action', 'name': name})

    def set_bitrate(self, bitrate):
        self._send({'action': 'bitrate', 'bitrate': bitrate})

    def switch_screen(self, index):
        with self.state_lock:
            if (self.screen_change is not None or type(index) is not int or not self.started.is_set()
                    or not 0 <= index < len(self.info.get('screens', ()))):
                return False
            self.input.release(preserve_pointer_options=True)
            self.screen_change = index
            self.screen_result = None
            self.started.clear()
            self._send({'action': 'switch_screen', 'screen': index})
            return True

    def change_video(self, profile):
        with self.state_lock:
            if (self.screen_change is not None or not self.started.is_set() or self.closing or self.error
                    or not self.info or not isinstance(profile, VideoProfile)):
                return False
            self.input.release(preserve_pointer_options=True)
            self.screen_change = self.info['screen']
            self.video_change = profile
            self.screen_result = None
            self.started.clear()
            self._send({'action': 'video_profile', **profile.native()})
            return True

    def poll_screen(self):
        with self.state_lock:
            if self.error or self.closing:
                raise ProtocolError(self.error or 'native desktop capture is closing')
            if self.screen_result is not None and self.started.is_set():
                result = self.screen_result
                self.screen_change = self.screen_result = None
                self.video_change = None
                if result:
                    self.input.authorize(self.info['logical_width'], self.info['logical_height'])
                return result, dict(self.info)
            return None

    def start(self, *, authorized: bool, fps=30, bitrate=4000, timeout=30):
        self.begin(authorized=authorized, fps=fps, bitrate=bitrate)
        try:
            if not self.started.wait(timeout):
                raise ProtocolError("desktop authorization/capture timed out")
            return self.poll_start()
        except Exception:
            self.close()
            raise

    def begin(self, *, authorized: bool, fps=30, bitrate=4000):
        if authorized is not True:
            raise ProtocolError("SDK session authorization required before desktop capture")
        if (self.process is not None or type(fps) is not int or type(bitrate) is not int
                or not 1 <= fps <= 60 or not 256 <= bitrate <= 20000):
            raise ProtocolError("invalid desktop capture state or settings")
        self.closing, self.error, self.info = False, "", {}
        self.failure_reason = ""
        self.denied_actions = 0
        self.screen_change = self.screen_result = None
        self.video_change = None
        self.profile = VideoProfile(fps)
        self.started.clear()
        self.failed.clear()
        self.frames = queue.Queue(maxsize=4)
        self.process = subprocess.Popen([str(self.paths.binary), "--remote-media"],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=self.paths.environment())
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()
        try:
            self._send({"action": "start", "fps": fps, "bitrate": bitrate})
        except Exception:
            self.close()
            raise

    def poll_start(self):
        if not self.started.is_set():
            return None
        with self.state_lock:
            if self.error or not self.info or self.closing:
                raise ProtocolError(self.error or "desktop capture did not start")
            self.input.authorize(self.info["logical_width"], self.info["logical_height"])
            return dict(self.info)

    def _fail(self, message):
        with self.state_lock:
            self.error = self.error or message
            self.input.authorized = False
            self.failed.set()
            self.started.set()

    def _read(self):
        process = self.process
        try:
            while process and process.stdout:
                line = process.stdout.readline(3 * 1024 * 1024 + 1)
                if not line:
                    break
                if self.closing:
                    continue  # Drain stdout while the native process releases input.
                if len(line) > 3 * 1024 * 1024:
                    raise ProtocolError("native media IPC frame too large")
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ProtocolError("invalid native media event")
                if event.get("event") == "started":
                    screen = event.get('screen', 0)
                    if any(type(event.get(key)) is not int or not 1 <= event[key] <= 16384
                           for key in ("width", "height", "logical_width", "logical_height")):
                        raise ProtocolError("invalid native capture geometry")
                    if type(event.get("devices")) is not int or event["devices"] & 3 != 3:
                        raise ProtocolError("native capture did not grant keyboard and pointer")
                    screens = event.get('screens', [[event['logical_width'], event['logical_height']]])
                    if (not isinstance(screens, list) or not 1 <= len(screens) <= 16
                            or any(not isinstance(size, list) or len(size) != 2
                                   or any(type(value) is not int or not 1 <= value <= 16384 for value in size)
                                   for size in screens)
                            or type(screen) is not int or not 0 <= screen < len(screens)
                            or screens[screen] != [event['logical_width'], event['logical_height']]):
                        raise ProtocolError('invalid native screen list')
                    with self.state_lock:
                        if self.info and (self.screen_change != screen or self.screen_result is not None):
                            raise ProtocolError('unexpected native screen change')
                        if self.video_change and (screens != self.info['screens'] or self.info['devices'] != event['devices']):
                            raise ProtocolError('authorization changed during video adjustment')
                        expected = self.video_change or self.profile
                        if self.video_change or 'codec' in event:
                            for candidate in (expected, expected.fallback()):
                                if all(type(event.get(key)) is type(value) and event[key] == value
                                       for key, value in candidate.native().items()):
                                    self.profile = candidate
                                    break
                            else:
                                raise ProtocolError('unexpected native video profile')
                            if (max(event['width'], event['height']) > self.profile.max_width
                                    or min(event['width'], event['height']) > self.profile.max_height
                                    or event['width'] > event['logical_width'] or event['height'] > event['logical_height']):
                                raise ProtocolError('native stream exceeds authorized video dimensions')
                        if self.screen_change is not None:
                            self.frames = queue.Queue(maxsize=4)
                            self.screen_result = True
                        self.info = {key: event[key] for key in
                                     ("width", "height", "logical_width", "logical_height", "devices")}
                        self.info.update(screen=screen, screens=screens, **self.profile.native())
                elif event.get("event") == "frame":
                    frame = {key: event.get(key) for key in ("codec", "width", "height", "pts_ns", "keyframe")}
                    frame["data"] = base64.b64decode(event["data"], validate=True)
                    if (not self.info or event.get("codec") != self.profile.codec
                            or any(type(event.get(key)) is not int or event[key] != self.info[key]
                                   for key in ("width", "height"))):
                        raise ProtocolError("unsupported native media frame")
                    validate_video_payload(frame["codec"], frame["keyframe"], frame["data"])
                    while not self.closing:
                        with self.state_lock:
                            if self.screen_change is not None and self.screen_result is None:
                                break  # Drain frames from the previous screen.
                            if not self.started.is_set() and not frame["keyframe"]:
                                raise ProtocolError("native capture did not start with a keyframe")
                            try:
                                self.frames.put_nowait(frame)
                            except queue.Full:
                                pass
                            else:
                                self.started.set()  # Input starts after the first frame.
                                break
                        if self.failed.wait(.02):
                            break
                elif event.get("event") == "error":
                    name = event.get("message")
                    reason = {
                        "DesktopEncoderStalled": "encoder_stalled",
                        "DesktopEncoderEnded": "encoder_ended",
                        "DesktopEncoderFrameTooLarge": "encoder_frame_size",
                        "DesktopEncoderFailed": "encoder_failed",
                        "VideoProfileFailed": "video_profile_failed",
                        "InputNotAuthorizedOrInvalid": "native_input",
                        "RemoteDesktopPermissionOrCaptureFailed": "portal_permission_or_capture",
                    }.get(name, "native_media")
                    self.failure_reason = reason
                    raise ProtocolError("native desktop capture/input failed")
                elif event.get("event") == "action_denied":
                    self.denied_actions += 1
                elif event.get('event') == 'switch_failed':
                    with self.state_lock:
                        if self.screen_change is not None:
                            self.screen_result = False
                            self.started.set()
                elif event.get("event") == "stopped":
                    raise ProtocolError("native desktop capture ended")
                else:
                    raise ProtocolError("unknown native media event")
        except (OSError, ValueError, KeyError, TypeError) as error:
            if not self.closing:
                self._fail(str(error) if isinstance(error, ProtocolError) else
                           "native desktop capture/input failed")
                try:
                    self._send({"action": "shutdown"})
                except (OSError, ProtocolError):
                    pass
            # Keep the pipe readable until the worker closes its Portal. Otherwise
            # a full stdout pipe can prevent normal shutdown and key releases.
            if process and process.stdout:
                try:
                    while process.stdout.read(65536):
                        pass
                except OSError:
                    pass
        finally:
            if not self.closing:
                self._fail("native desktop capture ended")
            self.started.set()

    def dispatch(self, message: DesktopMessage):
        with self.state_lock:
            if self.error or self.closing:
                raise ProtocolError(self.error or "native desktop capture is closing")
            return self.input.dispatch(message)

    def next_frame(self, timeout=.1):
        with self.state_lock:
            if self.error or self.closing:
                raise ProtocolError(self.error or "native desktop capture is closing")
        try:
            frame = self.frames.get(timeout=timeout)
        except queue.Empty:
            frame = None
        with self.state_lock:
            if self.error or self.closing:
                raise ProtocolError(self.error or "native desktop capture is closing")
        return frame

    def close(self):
        with self.state_lock:
            self.closing = True
        try:
            self.input.release()
        except (OSError, ProtocolError):
            pass
        try:
            if self.process and self.process.poll() is None:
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
            if self.thread and self.thread is not threading.current_thread():
                self.thread.join(timeout=1)
            if self.process:
                for stream in (self.process.stdin, self.process.stdout):
                    if stream:
                        stream.close()
            self.process = None
            self.thread = None

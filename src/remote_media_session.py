"""Authorized desktop media/input loop, independent of the SDK network adapter."""
from __future__ import annotations

import time

from remote_media_protocol import FrameFeedback, H264AccessUnit, ImageFrame, VpxAccessUnit, frame_end
from remote_protocol import DesktopStream, ProtocolError, image_info


class FrameFeedbackTimeout(ProtocolError):
    pass


class DesktopMediaSession:
    """One event-loop owner supplies an authenticated desktop business stream.

    send receives complete wire buffers. The SDK adapter supplies the bound
    business after plugin confirmation. Capture requires Portal keyboard and
    pointer permission and waits for the first encoded keyframe.
    """

    def __init__(self, capture, send, *, clock=time.monotonic, feedback_timeout=5, window=4,
                 codec_family="vpx_h264", stream_marker=None):
        if (type(window) is not int or not 1 <= window <= 128
                or type(feedback_timeout) not in (int, float) or not 0 < feedback_timeout <= 60):
            raise ProtocolError("invalid media feedback limits")
        if codec_family not in ("vpx_h264", "h264_legacy"):
            raise ProtocolError("unsupported desktop codec family")
        if stream_marker is None:
            stream_marker = 5 if codec_family == "vpx_h264" else 0
        if type(stream_marker) is not int or not 0 <= stream_marker <= 255:
            raise ProtocolError("invalid desktop stream marker")
        self.capture, self.send, self.clock = capture, send, clock
        self.feedback_timeout, self.window = feedback_timeout, window
        self.codec_family, self.stream_marker = codec_family, stream_marker
        self.active = False
        self.geometry = {}
        self.pending = {}
        self.frame_id = 0
        self.sent_frame = False
        self.received_feedback = False
        self.stream = DesktopStream()

    def start(self, *, authorized=False, **settings):
        if authorized is not True:
            raise ProtocolError("SDK session authorization required before desktop media")
        if self.active:
            raise ProtocolError("desktop media session already active")
        try:
            return self.activate(self.capture.start(authorized=authorized, **settings))
        except Exception:
            self.close()
            raise

    def activate(self, geometry):
        self.geometry = geometry
        self.active = True
        self.send(image_info(geometry["width"], geometry["height"]).encode())
        return dict(geometry)

    def change_screen(self, geometry, *, legacy=None):
        self.pending.clear()
        self.sent_frame = False
        if legacy is not None:
            self.codec_family = "h264_legacy" if legacy else "vpx_h264"
            self.stream_marker = 0 if legacy else 5
            if legacy:
                self.frame_id &= 0xFFFF
        self.activate(geometry)

    def pump(self, timeout=.1) -> bool:
        if not self.active:
            raise ProtocolError("desktop media session is not active")
        try:
            if any(self.clock() - started >= self.feedback_timeout for started in self.pending.values()):
                raise FrameFeedbackTimeout("desktop frame feedback timed out")
            if len(self.pending) >= self.window:
                return False
            frame = self.capture.next_frame(timeout=timeout)
            if frame is None:
                return False
            if frame["width"] != self.geometry["width"] or frame["height"] != self.geometry["height"]:
                raise ProtocolError("desktop geometry changed without renegotiation")
            if (frame["codec"] != self.geometry.get("codec", "h264")
                    or self.codec_family == "h264_legacy" and frame["codec"] != "h264"
                    or not self.sent_frame and frame["keyframe"] is not True):
                raise ProtocolError("desktop stream requires a keyframe and the negotiated codec")
            if self.codec_family == "vpx_h264":
                unit = VpxAccessUnit(frame["width"], frame["height"], self.frame_id,
                                     frame["keyframe"], frame["data"], codec=frame["codec"])
                message = ImageFrame.vpx(unit).message()
                mask = 0xFFFFFFFF
            else:
                unit = H264AccessUnit(frame["width"], frame["height"], self.frame_id,
                                      frame["keyframe"], frame["data"])
                message = ImageFrame.h264(unit).message()
                mask = 0xFFFF
            self.pending[self.frame_id] = self.clock()
            self.send(message.encode())
            self.send(frame_end(self.stream_marker).encode())
            self.frame_id = (self.frame_id + 1) & mask
            self.sent_frame = True
            return True
        except Exception:
            self.close()
            raise

    def feed(self, data: bytes) -> int:
        if not self.active:
            raise ProtocolError("desktop media session is not active")
        try:
            handled = 0
            for message in self.stream.feed(data):
                handled += self._message(message)
            return handled
        except Exception:
            self.close()
            raise

    def _message(self, message):
        if message.group == 0x01 and message.kind == 0x19:
            feedback = FrameFeedback.decode(message)
            if feedback.frame_id in self.pending:
                del self.pending[feedback.frame_id]
                self.received_feedback = True
                return 1
            return 0
        return int(bool(self.capture.dispatch(message)))

    def feed_message(self, message):
        """Handle an atomic unreliable message without touching stream fragments."""
        if not self.active:
            raise ProtocolError("desktop media session is not active")
        try:
            return self._message(message)
        except Exception:
            self.close()
            raise

    def close(self):
        self.active = False
        try:
            self.capture.close()
        finally:
            self.geometry = {}
            self.pending.clear()
            self.frame_id = 0
            self.sent_frame = False
            self.received_feedback = False
            self.stream = DesktopStream()

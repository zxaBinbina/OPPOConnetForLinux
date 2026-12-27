"""Authorized desktop media/input loop, independent of the SDK network adapter."""
from __future__ import annotations

import time

from remote_media_protocol import FrameFeedback, H264AccessUnit, ImageFrame, frame_end
from remote_protocol import DesktopStream, ProtocolError, image_info


class DesktopMediaSession:
    """One event-loop owner supplies an authenticated desktop business stream.

    send receives complete wire buffers. Until the SDK adapter recovers peer and
    session authorization, production ReceiverSession must not construct this
    loop. Capture also checks Portal keyboard/pointer permission and a first AU.
    """

    def __init__(self, capture, send, *, clock=time.monotonic, feedback_timeout=5, window=4):
        if (type(window) is not int or not 1 <= window <= 128
                or type(feedback_timeout) not in (int, float) or not 0 < feedback_timeout <= 60):
            raise ProtocolError("invalid media feedback limits")
        self.capture, self.send, self.clock = capture, send, clock
        self.feedback_timeout, self.window = feedback_timeout, window
        self.active = False
        self.geometry = {}
        self.pending = {}
        self.frame_id = 0
        self.sent_frame = False
        self.stream = DesktopStream()

    def start(self, *, authorized=False, **settings):
        if authorized is not True:
            raise ProtocolError("SDK session authorization required before desktop media")
        if self.active:
            raise ProtocolError("desktop media session already active")
        try:
            self.geometry = self.capture.start(authorized=authorized, **settings)
            self.active = True
            self.send(image_info(self.geometry["width"], self.geometry["height"]).encode())
            return dict(self.geometry)
        except Exception:
            self.close()
            raise

    def pump(self, timeout=.1) -> bool:
        if not self.active:
            raise ProtocolError("desktop media session is not active")
        try:
            if any(self.clock() - started >= self.feedback_timeout for started in self.pending.values()):
                raise ProtocolError("desktop frame feedback timed out")
            if len(self.pending) >= self.window:
                return False
            frame = self.capture.next_frame(timeout=timeout)
            if frame is None:
                return False
            if frame["width"] != self.geometry["width"] or frame["height"] != self.geometry["height"]:
                raise ProtocolError("desktop geometry changed without renegotiation")
            if frame["codec"] != "h264" or not self.sent_frame and frame["keyframe"] is not True:
                raise ProtocolError("desktop stream must begin with an H.264 keyframe")
            unit = H264AccessUnit(frame["width"], frame["height"], self.frame_id,
                                  frame["keyframe"], frame["data"])
            self.pending[self.frame_id] = self.clock()
            self.send(ImageFrame.h264(unit).message().encode())
            self.send(frame_end().encode())
            self.frame_id = (self.frame_id + 1) & 0xFFFF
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
                if message.group == 0x01 and message.kind == 0x19:
                    feedback = FrameFeedback.decode(message)
                    if feedback.frame_id in self.pending:
                        del self.pending[feedback.frame_id]
                        handled += 1
                elif self.capture.dispatch(message):
                    handled += 1
            return handled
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
            self.stream = DesktopStream()

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_input import InputDispatcher
from remote_media_protocol import FrameFeedback, H264AccessUnit, ImageFrame, VpxH264AccessUnit
from remote_media_session import DesktopMediaSession
from remote_protocol import DesktopMessage, ProtocolError


class Capture:
    def __init__(self):
        self.started = self.closed = 0
        self.operations, self.frames = [], []
        self.input = InputDispatcher(self.operations.append)

    def start(self, *, authorized, **settings):
        self.started += 1
        self.input.authorize(1280, 960)
        return {"width": 640, "height": 480, "logical_width": 1280, "logical_height": 960, "devices": 3}

    def next_frame(self, timeout):
        return self.frames.pop(0) if self.frames else None

    def dispatch(self, message):
        return self.input.dispatch(message)

    def close(self):
        self.closed += 1
        self.input.release()

    def append(self, *, keyframe=True):
        self.frames.append({"width": 640, "height": 480, "codec": "h264", "keyframe": keyframe,
                            "pts_ns": 0, "data": b"\0\0\0\1" + bytes((0x65 if keyframe else 0x41, 1))})


class MediaSessionTests(unittest.TestCase):
    def setUp(self):
        self.capture, self.output, self.now = Capture(), [], 0
        self.session = DesktopMediaSession(self.capture, self.output.append, clock=lambda: self.now,
                                           window=2, feedback_timeout=3)

    def test_no_capture_without_authenticated_session_and_frame_counters_wrap(self):
        for value in (False, 1, None):
            with self.assertRaises(ProtocolError):
                self.session.start(authorized=value)
        self.assertEqual(self.capture.started, 0)
        self.session.start(authorized=True)
        self.session.frame_id = 0xFFFFFFFF
        self.capture.append()
        self.capture.append(keyframe=False)
        self.assertTrue(self.session.pump())
        self.assertTrue(self.session.pump())
        messages = [DesktopMessage.decode(raw) for raw in self.output]
        self.assertEqual([message.type_label for message in messages], ["01 0c", "01 0a", "01 0f", "01 0a", "01 0f"])
        ids = [VpxH264AccessUnit.decode(ImageFrame.decode(message).payload).frame_id
               for message in messages if message.kind == 10]
        self.assertEqual(ids, [0xFFFFFFFF, 0])
        self.assertEqual(messages[2].header_flags, bytes((0, 5, 0)))
        self.session.close()

    def test_feedback_controls_bounded_sending_and_future_feedback_does_not_free_space(self):
        self.session.start(authorized=True)
        for _ in range(3):
            self.capture.append()
        self.session.pump()
        self.session.pump()
        self.assertFalse(self.session.pump())
        self.assertEqual(len(self.capture.frames), 1)
        self.assertEqual(self.session.feed(FrameFeedback(99).message().encode()), 0)
        self.assertEqual(len(self.session.pending), 2)
        feedback = FrameFeedback(1).message().encode()
        self.assertEqual(self.session.feed(feedback[:10]), 0)
        self.assertEqual(self.session.feed(feedback[10:]), 1)
        self.assertTrue(self.session.pump())
        self.assertEqual(set(self.session.pending), {0, 2})
        self.session.close()

    def test_timeout_and_malformed_feedback_release_held_input(self):
        for failure in ("timeout", "malformed"):
            with self.subTest(failure=failure):
                self.session.start(authorized=True)
                self.capture.append()
                self.session.pump()
                self.session.feed(bytes.fromhex("040000000400000011000000"))
                if failure == "timeout":
                    self.now += 3
                    with self.assertRaisesRegex(ProtocolError, "feedback timed out"):
                        self.session.pump()
                else:
                    with self.assertRaises(ProtocolError):
                        self.session.feed(DesktopMessage(1, 0x19, bytes(20)).encode())
                self.assertFalse(self.session.active)
                self.assertFalse(self.capture.input.authorized)
                self.assertFalse(self.capture.input.held_keys)
        self.assertEqual([op["pressed"] for op in self.capture.operations if op["type"] == "keycode"],
                         [True, False, True, False])

    def test_send_failure_closes_capture_before_reuse(self):
        self.session.start(authorized=True)
        self.session.feed(bytes.fromhex("040000000400000011000000"))
        self.capture.append()
        self.session.send = lambda data: (_ for _ in ()).throw(OSError("transport closed"))
        with self.assertRaises(OSError):
            self.session.pump()
        self.assertFalse(self.session.active)
        self.assertFalse(self.session.pending)
        self.assertFalse(self.capture.input.held_keys)
        self.session.send = self.output.append
        self.session.start(authorized=True)
        self.assertEqual(self.session.frame_id, 0)
        self.session.close()

    def test_synchronous_feedback_during_send_is_retained(self):
        self.session.start(authorized=True)
        self.capture.append()
        def send(raw):
            message = DesktopMessage.decode(raw)
            if message.kind == 10:
                unit = VpxH264AccessUnit.decode(ImageFrame.decode(message).payload)
                self.session.feed(FrameFeedback(unit.frame_id).message().encode())
        self.session.send = send
        self.session.pump()
        self.assertFalse(self.session.pending)
        self.session.close()

    def test_invalid_capture_codec_geometry_and_initial_delta_frame_end_the_session(self):
        for changes in ({"keyframe":False}, {"codec":"vp8"}, {"width":1280}):
            with self.subTest(changes=changes):
                self.session.start(authorized=True)
                self.capture.append()
                self.capture.frames[0].update(changes)
                self.session.feed(bytes.fromhex("040000000400000011000000"))
                with self.assertRaises(ProtocolError):
                    self.session.pump()
                self.assertFalse(self.session.active)
                self.assertFalse(self.capture.input.held_keys)
                self.assertFalse(self.session.pending)

    def test_legacy_h264_keeps_its_16_bit_counter_as_an_explicit_family(self):
        session = DesktopMediaSession(self.capture, self.output.append, codec_family="h264_legacy")
        session.start(authorized=True)
        session.frame_id = 65535
        self.capture.append()
        session.pump()
        self.assertEqual(session.frame_id, 0)
        message = DesktopMessage.decode(self.output[-2])
        self.assertEqual(H264AccessUnit.decode(ImageFrame.decode(message).payload).frame_id, 65535)
        session.close()


if __name__ == "__main__":
    unittest.main()

from pathlib import Path
import json
import os
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_capture import NativeDesktopCapture
from remote_protocol import DesktopMessage, ProtocolError


WORKER = r'''#!/usr/bin/env python3
import base64, json, os, sys
mode = os.environ.get("OPPO_CAPTURE_FIXTURE_MODE", "normal")
sequence = 0
def emit(value):
    print(json.dumps(value), flush=True)
def frame():
    global sequence
    emit({"event":"frame", "codec":"h264", "width":640, "height":480,
          "pts_ns":sequence, "keyframe":sequence == 0,
          "data":base64.b64encode(b"\x00\x00\x00\x01" + bytes([0x65 if sequence == 0 else 0x41, sequence])).decode()})
    sequence += 1
for line in sys.stdin:
    command = json.loads(line)
    with open(os.environ["OPPO_CAPTURE_FIXTURE_LOG"], "a") as log:
        log.write(json.dumps(command) + "\n")
    if command["action"] == "start":
        emit({"event":"started", "width":True if mode == "bad_geometry" else 640,
              "height":480, "logical_width":1920, "logical_height":1440, "devices":3})
        if mode != "no_frame": frame()
    elif command["action"] == "fixture_frames":
        for _ in range(command["count"]): frame()
    elif command["action"] == "shutdown":
        if mode == "flush_close":
            sys.stdout.write('{"event":"stopped"}\n' * 30000)
            sys.stdout.flush()
        break
'''


class FixturePaths:
    def __init__(self, directory):
        self.binary = Path(directory) / "worker"
        self.log = Path(directory) / "commands.jsonl"
        self.mode = "normal"
        self.binary.write_text(WORKER, encoding="utf-8")
        self.binary.chmod(0o700)

    def environment(self):
        return {**os.environ, "OPPO_CAPTURE_FIXTURE_MODE": self.mode,
                "OPPO_CAPTURE_FIXTURE_LOG": str(self.log)}


class DesktopCaptureTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="oppo-capture-test-")
        self.paths = FixturePaths(self.directory.name)
        self.capture = NativeDesktopCapture(self.paths)

    def tearDown(self):
        self.capture.close()
        self.directory.cleanup()

    def test_authorization_and_invalid_settings_start_no_process(self):
        with patch("remote_capture.subprocess.Popen") as spawn:
            for settings in ({"authorized":False}, {"authorized":1},
                             {"authorized":True,"fps":True},
                             {"authorized":True,"bitrate":255}):
                with self.assertRaises(ProtocolError):
                    self.capture.start(**settings)
            spawn.assert_not_called()

    def test_ordered_access_units_are_preserved_for_a_slow_consumer(self):
        info = self.capture.start(authorized=True, timeout=2)
        self.assertEqual((info["logical_width"], info["width"]), (1920, 640))
        first = self.capture.next_frame(timeout=1)
        self.capture._send({"action":"fixture_frames", "count":3})
        frames = [first] + [self.capture.next_frame(timeout=1) for _ in range(3)]
        self.assertEqual([value["pts_ns"] for value in frames], [0, 1, 2, 3])
        self.assertEqual([value["data"][-1] for value in frames], [0, 1, 2, 3])
        self.assertEqual([value["keyframe"] for value in frames], [True, False, False, False])

    def test_relative_mouse_and_accumulated_wheel_reach_worker_ipc(self):
        self.capture.start(authorized=True, timeout=2)
        self.capture.dispatch(DesktopMessage(None, 3, struct.pack('<BBbBhh', 1, 0, 0, 2, -1000, 2000)))
        for _ in range(2):
            self.capture.dispatch(DesktopMessage(None, 3, struct.pack('<BBbBhh', 11, 0, 60, 0, -1, -1)))
        self.capture.close()
        commands = [json.loads(line) for line in self.paths.log.read_text().splitlines()]
        inputs = [value for value in commands if value['action'] == 'input']
        self.assertEqual(inputs, [
            {'action': 'input', 'type': 'motion_relative', 'dx': -58, 'dy': 88},
            {'action': 'input', 'type': 'axis', 'axis': 0, 'steps': -1},
        ])

    def test_overload_revokes_input_and_stops_worker_instead_of_dropping_frames(self):
        self.capture.start(authorized=True, timeout=2)
        self.capture.next_frame(timeout=1)
        self.capture._send({"action":"fixture_frames", "count":5})
        self.assertTrue(self.capture.failed.wait(2))
        self.assertFalse(self.capture.input.authorized)
        with self.assertRaisesRegex(ProtocolError, "consumer is too slow"):
            self.capture.next_frame()
        self.capture.process.wait(timeout=2)
        self.assertEqual(self.capture.frames.qsize(), 4)

    def test_metadata_without_a_first_frame_does_not_authorize_input(self):
        self.paths.mode = "no_frame"
        with self.assertRaisesRegex(ProtocolError, "timed out"):
            self.capture.start(authorized=True, timeout=.1)
        self.assertFalse(self.capture.input.authorized)
        self.assertIsNone(self.capture.process)

    def test_malformed_geometry_fails_startup_and_closes_worker(self):
        self.paths.mode = "bad_geometry"
        with self.assertRaisesRegex(ProtocolError, "geometry"):
            self.capture.start(authorized=True, timeout=2)
        self.assertFalse(self.capture.input.authorized)
        self.assertIsNone(self.capture.process)

    def test_close_drains_stdout_releases_ctrl_and_allows_a_fresh_session(self):
        self.paths.mode = "flush_close"
        self.capture.start(authorized=True, timeout=2)
        self.assertTrue(self.capture.dispatch(DesktopMessage(None, 0x04, bytes.fromhex("11000000"))))
        process = self.capture.process
        started = time.monotonic()
        self.capture.close()
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(process.returncode, 0)
        commands = [json.loads(line) for line in self.paths.log.read_text().splitlines()]
        self.assertEqual([value["pressed"] for value in commands if value.get("type") == "keycode"],
                         [True, False])
        self.assertEqual(commands[-1]["action"], "shutdown")
        self.paths.mode = "normal"
        self.capture.start(authorized=True, timeout=2)
        self.assertEqual(self.capture.next_frame(timeout=1)["pts_ns"], 0)


if __name__ == "__main__":
    unittest.main()

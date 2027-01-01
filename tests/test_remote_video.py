from pathlib import Path
import shutil
import struct
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_desktop_controls import VideoProfile, desktop_video_request
from remote_media_protocol import FrameFeedback, H264AccessUnit, ImageFrame, VpxAccessUnit, VpxH264AccessUnit
from remote_media_session import DesktopMediaSession
from remote_protocol import DesktopMessage, ProtocolError
from test_remote_media_session import Capture


def quality(params):
    data = params.encode('ascii')
    return DesktopMessage(1, 0x1d, struct.pack('<I', len(data)) + data + bytes(4))


class RemoteVideoTests(unittest.TestCase):
    def test_controller_limits_and_quality_merge_in_any_order(self):
        size = DesktopMessage(0xf2, 0x1b, struct.pack('<HHB3x', 720, 1280, 1))
        fps = DesktopMessage(1, 0x34, struct.pack('<III', 60, 1, 1))
        for encoding, name, color, mode, expected in (
                (1, 'vp8', 0, 4, 2400), (2, 'vp9', 1, 3, 5000),
                (3, 'h264', 1, 5, 8000), (5, 'h265', 1, None, 5000)):
            preset = quality(f'layer=1;encoding={encoding};format={color};' + (f'mode={mode}' if mode else ''))
            for messages in ([preset, size, fps], [fps, size, preset]):
                profile = VideoProfile()
                for message in messages:
                    profile, bitrate = desktop_video_request(message, profile)
                    self.assertEqual(bitrate, expected if message == preset else None)
                self.assertEqual(profile, VideoProfile(60, 1280, 720, name, color == 0))
        legacy, kbps = desktop_video_request(DesktopMessage(1, 0x17, bytes.fromhex('090f0100')), profile)
        self.assertEqual((legacy, kbps), (VideoProfile(60, 1280, 720, 'h264', False, True), 5000))
        reset, _ = desktop_video_request(DesktopMessage(1, 0x34, struct.pack('<III', 0, 1, 0)), legacy)
        self.assertEqual(reset.fps, 30)
        reset, _ = desktop_video_request(DesktopMessage(0xf2, 0x1b, bytes(8)), reset)
        self.assertEqual((reset.max_width, reset.max_height), (3840, 2160))

    def test_invalid_limits_and_unknown_or_duplicate_parameters_are_not_commands(self):
        for msg in (
            DesktopMessage(1, 0x1b, bytes(8)),
            DesktopMessage(0xf2, 0x1b, struct.pack('<HHB3x', 65535, 1024, 1)),
            DesktopMessage(0xf2, 0x1b, struct.pack('<HHB3x', 0, 1080, 1)),
            DesktopMessage(0xf2, 0x1b, struct.pack('<HHB3x', 640, 480, 2)),
            DesktopMessage(0xf2, 0x1b, bytes(7) + b'\x01'),
            DesktopMessage(1, 0x34, struct.pack('<III', 61, 1, 1)),
            DesktopMessage(1, 0x34, struct.pack('<III', 0, 1, 1)),
            DesktopMessage(1, 0x34, struct.pack('<III', 30, 0, 1)),
            DesktopMessage(1, 0x34, struct.pack('<III', 30, 1, 2)),
            DesktopMessage(1, 0x34, bytes(13)),
            DesktopMessage(1, 0x17, bytes.fromhex('090f0001')),
            quality('layer=1;encoding=4;format=1'),
            quality('layer=2;encoding=3;format=1'),
            quality('layer=1;encoding=3;format=1;encoding=1'),
            quality('layer=1;encoding=3;format=1;mode=5;any=1'),
            quality('layer=1;encoding=3;format=1;mode=9'),
            quality('encoding=3;format=1'),
            quality('layer=1;encoding=3;format=1\x00'),
            quality('layer=1;encoding=vp8enc;format=1'),
        ):
            self.assertIsNone(desktop_video_request(msg))

    def test_encoded_frames_use_the_negotiated_codec_and_preserve_counters_across_changes(self):
        capture, output = Capture(), []
        session = DesktopMediaSession(capture, output.append)
        geometry = session.start(authorized=True)
        session.frame_id = 0x1fffe
        capture.append()
        session.pump()
        session.change_screen({**geometry, 'codec': 'vp8'}, legacy=False)
        self.assertEqual(session.feed_message(FrameFeedback(0x1fffe).message()), 0)
        capture.append()
        capture.frames[0].update(codec='vp8', data=bytes.fromhex('9000009d012a8002e001'))
        session.pump()
        frame = ImageFrame.decode(DesktopMessage.decode(output[-2]))
        unit = VpxAccessUnit.decode(frame.payload)
        self.assertEqual((unit.codec, unit.frame_id, frame.kind), ('vp8', 0x1ffff, 10))
        self.assertEqual(DesktopMessage.decode(output[-1]).header_flags, bytes((0, 5, 0)))
        self.assertEqual(session.feed_message(FrameFeedback(unit.frame_id).message()), 1)
        with self.assertRaises(ProtocolError):
            VpxH264AccessUnit.decode(frame.payload)
        session.change_screen({**geometry, 'codec': 'h264'}, legacy=True)
        capture.append()
        session.pump()
        frame = ImageFrame.decode(DesktopMessage.decode(output[-2]))
        self.assertEqual((frame.kind, H264AccessUnit.decode(frame.payload).frame_id), (9, 0))
        self.assertEqual(DesktopMessage.decode(output[-1]).header_flags, bytes(3))
        session.close()

    @unittest.skipUnless(shutil.which('gst-launch-1.0') and shutil.which('gst-inspect-1.0'), 'requires GStreamer')
    def test_native_keyframe_signatures_and_recovered_codec_numbers_with_real_gstreamer(self):
        for codec, number, chain in (
            ('vp8', 1, 'vp8enc deadline=1'),
            ('vp9', 2, 'vp9enc deadline=1 lag-in-frames=0'),
            ('h264', 3, 'x264enc tune=zerolatency ! h264parse ! video/x-h264,stream-format=byte-stream,alignment=au'),
            ('h265', 5, 'x265enc tune=zerolatency option-string=pools=2 ! h265parse ! video/x-h265,stream-format=byte-stream,alignment=au')
        ):
            with self.subTest(codec=codec):
                if subprocess.run(['gst-inspect-1.0', chain.split()[0]], capture_output=True, timeout=5).returncode:
                    continue
                result = subprocess.run(['gst-launch-1.0', '-q', 'videotestsrc', 'num-buffers=1',
                                         '!', 'video/x-raw,format=I420,width=320,height=240', '!',
                                         *chain.split(), '!', 'fdsink', 'fd=1'], capture_output=True, timeout=8, check=True)
                unit = VpxAccessUnit(320, 240, 1234, True, result.stdout, codec=codec)
                wire = unit.encode()
                self.assertEqual(wire[12], number)
                self.assertEqual(VpxAccessUnit.decode(wire), unit)
                for invalid in (wire[:-1], wire[:12] + bytes([4]) + wire[13:], wire[:20] + bytes(len(wire) - 20)):
                    with self.assertRaises(ProtocolError):
                        VpxAccessUnit.decode(invalid)


if __name__ == '__main__':
    unittest.main()

from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_media_protocol import FrameFeedback, H264AccessUnit, ImageFrame, VpxH264AccessUnit, frame_end
from remote_protocol import DesktopMessage, DesktopStream, ProtocolError, image_info


class MediaWireTests(unittest.TestCase):
    def test_native_constructor_layout_has_a_four_byte_outer_trailer(self):
        # Independently reproduced by running the pinned 13c7b0 instructions in
        # Unicorn with only buffer allocation/copy callbacks, no Windows APIs.
        raw = bytes.fromhex(
            "2f000000010000002300000009000000000000008002e001"
            "000102030405060708090a0b0c0d0e0f101112130000000165888400000000")
        message = DesktopMessage.decode(raw)
        self.assertEqual(message.type_label, "01 09")
        self.assertEqual(message.trailer, bytes(4))
        self.assertEqual(len(message.body), 35)
        frame = ImageFrame.decode(message)
        self.assertEqual(frame.rectangle, (0, 0, 640, 480))
        self.assertEqual(frame.payload, bytes(range(20)) + bytes.fromhex("00000001658884"))
        self.assertEqual(frame.message().encode(), raw)

    def test_fragmented_media_and_input_do_not_consume_the_trailer_as_a_header(self):
        unit = H264AccessUnit(640, 480, 0xFFFF, True, bytes.fromhex("00000001658884"), 0x1234, 9)
        media = ImageFrame.h264(unit).message().encode()
        keyboard = bytes.fromhex("040000000400000011000000")
        raw = media + frame_end(7).encode() + keyboard + image_info(640, 480).encode()
        stream, messages = DesktopStream(), []
        for position in range(0, len(raw), 7):
            messages.extend(stream.feed(raw[position:position + 7]))
        self.assertEqual([message.type_label for message in messages], ["01 09", "01 0f", "04", "01 0c"])
        decoded = H264AccessUnit.decode(ImageFrame.decode(messages[0]).payload)
        self.assertEqual(decoded, unit)
        self.assertEqual(messages[1].header_flags, bytes((0, 7, 0)))
        self.assertEqual(b"".join(message.encode() for message in messages), raw)

    def test_h264_header_keeps_geometry_counter_and_opaque_encoder_fields(self):
        raw = bytes.fromhex("ff7f000080020000e001000034120000ffff0109") + bytes.fromhex("00000001658884")
        unit = H264AccessUnit.decode(raw)
        self.assertEqual((unit.width, unit.height, unit.frame_id, unit.keyframe), (640, 480, 65535, True))
        self.assertEqual((unit.display_flags, unit.encoder_flags), (0x1234, 9))
        self.assertEqual(unit.encode(), raw)
        for invalid in (raw[:20], b"xxxx" + raw[4:], raw[:18] + b"\x02" + raw[19:], raw[:20] + b"no-h264"):
            with self.subTest(invalid=invalid), self.assertRaises(ProtocolError):
                H264AccessUnit.decode(invalid)
        with self.assertRaises(ProtocolError):
            H264AccessUnit(640, 480, 65536, True, unit.data).encode()

    def test_only_the_recovered_image_constructor_can_use_a_trailer(self):
        media = ImageFrame.h264(H264AccessUnit(16, 16, 0, True, b"\0\0\1\x65")).message()
        # Standard compact frames remain readable; unknown trailing lengths fail.
        compact = DesktopMessage(media.group, media.kind, media.body).encode()
        self.assertEqual(ImageFrame.decode(DesktopMessage.decode(compact)).trailer, b"")
        for length in (1, 2, 3, 5, 8):
            raw = bytearray(compact + bytes(length))
            struct.pack_into("<I", raw, 0, len(raw) - 8)
            with self.subTest(length=length), self.assertRaises(ProtocolError):
                DesktopMessage.decode(bytes(raw))
        with self.assertRaises(ProtocolError):
            DesktopMessage(0xF2, 0x4C, bytes(4), trailer=bytes(4)).encode()
        with self.assertRaises(ProtocolError):
            DesktopMessage(None, 0x04, bytes(4), trailer=bytes(4)).encode()

    def test_frame_feedback_matches_the_control_desktop_constructor(self):
        raw = bytes.fromhex("20000000010400001800000019000000") + struct.pack("<6I", 2, 7, 11, 0x180003, 65535, 9)
        feedback = FrameFeedback.decode(DesktopMessage.decode(raw))
        self.assertEqual((feedback.frame_id, feedback.counter, feedback.parameter, feedback.decode_time_ms),
                         (65535, 2, 7, 11))
        self.assertEqual((feedback.profile, feedback.reserved), (0x180003, 9))
        self.assertEqual(feedback.message().encode(), raw)
        for message in (DesktopMessage(1, 0x19, bytes(20)), DesktopMessage(1, 0x1A, bytes(24))):
            with self.assertRaises(ProtocolError):
                FrameFeedback.decode(message)

    def test_phone_selected_vpx_h264_header_preserves_geometry_and_32_bit_id(self):
        # Header values independently confirmed by the successful Windows trace.
        raw = bytes.fromhex("0000010180073804ffffffff0300030107000000") + bytes.fromhex("00000001658884")
        frame = VpxH264AccessUnit.decode(raw)
        self.assertEqual((frame.width, frame.height, frame.frame_id, frame.encoding_mode, frame.color_flags),
                         (1920, 1080, 0xFFFFFFFF, 3, 1))
        self.assertEqual(frame.encode(), raw)
        message = ImageFrame.vpx_h264(frame).message()
        self.assertEqual(message.type_label, "01 0a")
        self.assertEqual(ImageFrame.decode(DesktopMessage.decode(message.encode())).payload, raw)
        for invalid in (raw[:16] + bytes.fromhex("08000000") + raw[20:],
                        raw[:12] + b"\x01" + raw[13:], b"\0" * 4 + raw[4:]):
            with self.assertRaises(ProtocolError):
                VpxH264AccessUnit.decode(invalid)


if __name__ == "__main__":
    unittest.main()

from pathlib import Path
import json
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from analyze_windows_remote_trace import analyze
from trace_windows_remote import TraceBudget
from remote_sdk_protocol import SdkMessage, SdkPeerPacket, SdkSessionData
from remote_media_protocol import H264AccessUnit, ImageFrame, VpxH264AccessUnit, frame_end
from remote_protocol import DesktopMessage, KcpSegment


class TraceAnalysisTests(unittest.TestCase):
    def analyze_records(self, records, **options):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "buffers.bin"
            with path.open("wb") as output:
                for metadata, data in records:
                    header = json.dumps(metadata).encode()
                    output.write(struct.pack("<II", len(header), len(data)) + header + data)
            return analyze(path, **options)

    def test_lock_status_json_is_classified_without_publishing_body_values(self):
        body = json.dumps({"dateTransEvent":"report", "dateTransType":"queryLockStatusResult",
                           "dateTransMsgBody":{"requestId":"private-request-id",
                                               "msg":"private-body-text", "isLocked":True}}).encode()
        result = self.analyze_records([({"operation":"session_send_data", "session":4}, body)])
        self.assertEqual(result["framing"], {"sdk_data_transfer_json":1})
        self.assertEqual(result["data_transfer_types"], {"querylockstatusresult":1})
        self.assertEqual(result["message_types"], {})
        self.assertNotIn("private-request-id", json.dumps(result))
        self.assertNotIn("private-body-text", json.dumps(result))

    def test_unknown_data_transfer_type_never_enters_public_statistics(self):
        body = json.dumps({"dateTransEvent":"report", "dateTransType":"private-user-text",
                           "dateTransMsgBody":{}}).encode()
        result = self.analyze_records([({"operation":"session_send_data"}, body)])
        self.assertEqual(result["data_transfer_types"], {"unknown":1})
        self.assertNotIn("private-user-text", json.dumps(result))

    def test_distinct_sdk_sessions_do_not_share_an_incomplete_desktop_stream(self):
        # Two interleaved, partially delivered 01/0c messages must remain separate.
        frame = bytes.fromhex("1c00000001000000140000000c000000") + bytes(20)
        result = self.analyze_records([
            ({"operation":"session_send_data", "session":1}, frame[:10]),
            ({"operation":"session_send_data", "session":2}, frame),
            ({"operation":"session_send_data", "session":1}, frame[10:]),
        ])
        self.assertEqual(result["message_types"], {"01 0c":2})
        self.assertEqual(result["framing"], {"direct_desktop_stream":2})

    def test_full_video_budget_preserves_space_for_later_input(self):
        budget = TraceBudget(limit=256, bulk_limit=128)
        self.assertTrue(budget.reserve(128, bulk=True))
        self.assertFalse(budget.reserve(16, bulk=True))
        self.assertTrue(budget.reserve(64, bulk=False))
        self.assertTrue(budget.reserve(64, bulk=False))
        self.assertFalse(budget.reserve(1, bulk=False))
        self.assertEqual((budget.bytes, budget.bulk_bytes, budget.skipped), (256, 128, 2))

    def test_oversized_video_does_not_consume_the_input_budget(self):
        budget = TraceBudget(limit=256, bulk_limit=128)
        self.assertFalse(budget.reserve(1024, bulk=True))
        self.assertTrue(budget.reserve(100, bulk=False))
        self.assertEqual(budget.bytes, 100)

    def test_distinct_data_channels_keep_their_own_streams(self):
        keyboard = bytes.fromhex("040000000400000011000000")
        result = self.analyze_records([
            ({"operation":"ortc_channel_send", "context":"1", "channel":"first"}, keyboard[:8]),
            ({"operation":"ortc_channel_send", "context":"1", "channel":"second"}, keyboard),
            ({"operation":"ortc_channel_send", "context":"1", "channel":"first"}, keyboard[8:]),
        ])
        self.assertEqual(result["message_types"], {"04":2})
        self.assertEqual(result["framing"], {"direct_desktop_stream":2})

    def test_sdk20_buffers_are_parsed_per_channel_without_publishing_credentials(self):
        request = SdkMessage(0x060001, b"private-sdk-license").encode()
        reply = SdkMessage(0x030020, bytes(16)).encode()
        result = self.analyze_records([
            ({"operation":"decrypt", "context":"first"}, request[:7]),
            ({"operation":"decrypt", "context":"second"}, reply),
            ({"operation":"decrypt", "context":"first"}, request[7:] + reply),
        ])
        self.assertEqual(result["framing"], {"sdk20_stream":2})
        self.assertEqual(result["sdk_message_types"], {"060001":1, "030020":2})
        self.assertNotIn("private-sdk-license", json.dumps(result))
        self.assertEqual(result["message_types"], {})

    def test_padded_h264_frame_is_counted_without_publishing_screen_bytes(self):
        frame = ImageFrame.h264(H264AccessUnit(640, 480, 7, True, b"\0\0\0\1\x65private-screen-data"))
        result = self.analyze_records([({"operation":"desktop_send"}, frame.message().encode())])
        self.assertEqual(result["message_types"], {"01 09":1})
        self.assertEqual(result["media_formats"], {"h264_legacy":1})
        self.assertNotIn("private-screen-data", json.dumps(result))

    def test_live_sdk_attribute_is_detected_across_partial_headers(self):
        raw = SdkMessage(0x060001, b"private-sdk-license", attribute=0x1040).encode()
        result = self.analyze_records([
            ({"operation":"aes_encrypt", "context":"one"}, raw[:6]),
            ({"operation":"aes_encrypt", "context":"one"}, raw[6:]),
        ])
        self.assertEqual(result["sdk_message_types"], {"060001":1})
        self.assertEqual(result["framing"], {"sdk20_stream":1})
        self.assertNotIn("private-sdk-license", json.dumps(result))

    def test_live_vpx_h264_and_input_statistics_do_not_publish_input_or_video_content(self):
        unit = VpxH264AccessUnit(1920, 1080, 0x12345678, True, b"\0\0\0\1\x65private-screen-data")
        text = "private-typed-text".encode("utf-16-le")
        messages = [ImageFrame.vpx_h264(unit).message(), frame_end(5),
                    DesktopMessage(None, 3, struct.pack("<BBBBhh", 11, 0, 1, 0, 16384, 16384)),
                    DesktopMessage(None, 4, bytes.fromhex("11000000")),
                    DesktopMessage(None, 0x1F, struct.pack("<I", len(text) // 2) + text)]
        result = self.analyze_records([({"operation":"desktop_dispatch"}, message.encode()) for message in messages])
        self.assertEqual(result["media_formats"], {"vpx_h264":1})
        self.assertEqual(result["image_geometry"], {"1920x1080":1})
        self.assertEqual(result["frame_end_markers"], {"5":1})
        self.assertEqual(result["input_events"], {"pointer_wheel":1, "key_down":1,
                                                 "text_messages":1, "text_code_units":18})
        self.assertNotIn("private-screen-data", json.dumps(result))
        self.assertNotIn("private-typed-text", json.dumps(result))

    def test_passive_kcp_reassembly_handles_split_business_frames_reordering_and_duplicate_samples(self):
        unit = VpxH264AccessUnit(640, 480, 0, True, b"\0\0\0\1\x65private-screen-data")
        video = ImageFrame.vpx_h264(unit).message().encode()
        keyboard = bytes.fromhex("040000000400000011000000")
        stream = bytes([0xFF]) * 20 + video + frame_end(5).encode() + keyboard
        first = KcpSegment(0x51, sequence=0, data=stream[:43]).encode()
        second = KcpSegment(0x51, sequence=1, data=stream[43:]).encode()
        result = self.analyze_records([
            ({"operation":"chacha_decrypt", "context":"one"}, second),
            ({"operation":"chacha_decrypt", "context":"two"}, KcpSegment(0x51, data=keyboard).encode()),
            ({"operation":"chacha_decrypt", "context":"one"}, first),
            ({"operation":"chacha_decrypt", "context":"one"}, second),
        ], reassemble_kcp=True)
        replay = result["kcp_reassembly"]
        self.assertEqual(replay["streams"], 2)
        self.assertEqual(replay["message_types"], {"01 0a":1, "01 0f":1, "04":2})
        self.assertEqual(replay["contiguous_bytes"], len(stream) + len(keyboard))
        self.assertEqual(replay["envelope_or_unrecovered_bytes"], 20)
        self.assertEqual(replay["pending_segments"], 0)
        self.assertEqual(replay["errors"], {})
        self.assertEqual(result["message_types"], {})
        self.assertNotIn("private-screen-data", json.dumps(result))

    def test_passive_kcp_does_not_join_bytes_across_a_missing_sequence(self):
        keyboard = bytes.fromhex("040000000400000011000000")
        result = self.analyze_records([
            ({"operation":"chacha_decrypt"}, KcpSegment(0x51, sequence=1, data=keyboard).encode()),
        ], reassemble_kcp=True)
        self.assertEqual(result["kcp_reassembly"]["message_types"], {})
        self.assertEqual(result["kcp_reassembly"]["contiguous_bytes"], 0)
        self.assertEqual(result["kcp_reassembly"]["pending_segments"], 1)

    def test_peer_opaque_flags_do_not_split_an_sdk_stream_into_false_channels(self):
        keyboard = bytes.fromhex("040000000400000011000000")
        sdk = SdkSessionData(keyboard).message().encode()
        peer = (SdkPeerPacket(0x16, 0, sdk[:10]).stream_frame()
                + SdkPeerPacket(0x73, 0, sdk[10:]).stream_frame())
        result = self.analyze_records([
            ({"operation":"chacha_decrypt", "context":"peer"}, KcpSegment(0x51, data=peer).encode()),
        ], reassemble_kcp=True)
        replay = result["kcp_reassembly"]
        self.assertEqual(replay["peer_streams"], 1)
        self.assertEqual(replay["validated_sdk_peer_bytes"], len(peer))
        self.assertEqual(replay["sdk_message_types"], {"020006":1})
        self.assertEqual(replay["message_types"], {"04":1})
        self.assertEqual(replay["pending_sdk_bytes"], 0)
        self.assertEqual(replay["errors"], {})

    def test_unreliable_pointer_payload_uses_the_complete_peer_envelope(self):
        mouse = bytes.fromhex("08000000030000000100000000400040")
        raw = SdkPeerPacket(0x16, 0, SdkSessionData(mouse).message().encode()).encode()
        result = self.analyze_records([({"operation":"chacha_decrypt"}, raw)])
        self.assertEqual(result["framing"], {"sdk_peer_datagram":1})
        self.assertEqual(result["unreliable_peer_packets"]["input_events"], {"pointer_move":1})
        self.assertEqual(result["unreliable_peer_packets"]["peer_streams"], 1)
        self.assertEqual(result["unreliable_peer_packets"]["errors"], {})


if __name__ == "__main__":
    unittest.main()

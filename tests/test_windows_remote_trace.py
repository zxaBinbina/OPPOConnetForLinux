from pathlib import Path
import json
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from analyze_windows_remote_trace import analyze
from trace_windows_remote import TraceBudget
from remote_sdk_protocol import SdkMessage
from remote_media_protocol import H264AccessUnit, ImageFrame


class TraceAnalysisTests(unittest.TestCase):
    def analyze_records(self, records):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "buffers.bin"
            with path.open("wb") as output:
                for metadata, data in records:
                    header = json.dumps(metadata).encode()
                    output.write(struct.pack("<II", len(header), len(data)) + header + data)
            return analyze(path)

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
        keyboard = bytes.fromhex("040000001f00000011000000")
        result = self.analyze_records([
            ({"operation":"ortc_channel_send", "context":"1", "channel":"first"}, keyboard[:8]),
            ({"operation":"ortc_channel_send", "context":"1", "channel":"second"}, keyboard),
            ({"operation":"ortc_channel_send", "context":"1", "channel":"first"}, keyboard[8:]),
        ])
        self.assertEqual(result["message_types"], {"1f":2})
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


if __name__ == "__main__":
    unittest.main()

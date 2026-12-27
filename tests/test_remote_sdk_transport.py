from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_protocol import ProtocolError
from remote_sdk_protocol import SdkPeerPacket, SdkPeerHello
from remote_sdk_transport import SdkPeerReceiver
from remote_session import SdkSessionBoundary


class PeerReceiveTests(unittest.TestCase):
    def setUp(self):
        self.replies = []
        self.receiver = SdkPeerReceiver(self.replies.append, receive_sequence=17)

    def test_counter_announcement_does_not_skip_missing_data_or_authorize_input(self):
        self.assertEqual(self.receiver.accept(SdkPeerPacket(0, 1, struct.pack("<I", 737))), [])
        self.assertEqual(self.receiver.peer_last_sent, 737)
        self.assertEqual(self.receiver.receive_sequence, 17)
        self.assertEqual(self.receiver.accept(SdkPeerHello(bytes(32))), [])
        self.assertFalse(SdkSessionBoundary.ready)
        self.assertFalse(self.replies)

    def test_gap_recovery_duplicates_and_atomic_messages(self):
        late = SdkPeerPacket(22, 0, b"second", 19)
        self.assertEqual(self.receiver.accept(late), [])
        self.assertEqual(self.receiver.accept(late), [])
        self.assertEqual(self.receiver.pending_bytes, 6)
        self.assertEqual(self.receiver.accept(SdkPeerPacket(0, 0, b"atomic")), [b"atomic"])
        self.assertEqual(self.receiver.accept(SdkPeerPacket(0, 0, b"first", 18)), [b"first", b"second"])
        self.assertEqual(self.receiver.accept(late), [])
        self.assertEqual(self.receiver.pending_bytes, 0)
        self.assertEqual(self.receiver.receive_sequence, 19)
        self.assertEqual([reply.sequence for reply in self.replies], [19, 19, 18, 19])
        self.assertTrue(all(reply.command == 2 and not reply.body for reply in self.replies))

    def test_reorder_limits_and_conflicting_duplicate_fail_without_unbounded_growth(self):
        receiver = SdkPeerReceiver(self.replies.append, max_pending=1, max_pending_bytes=3)
        self.assertEqual(receiver.accept(SdkPeerPacket(0, 0, b"two", 2)), [])
        with self.assertRaisesRegex(ProtocolError, "limit"):
            receiver.accept(SdkPeerPacket(0, 0, b"tri", 3))
        with self.assertRaisesRegex(ProtocolError, "conflicting"):
            receiver.accept(SdkPeerPacket(0, 0, b"bad", 2))
        self.assertEqual(receiver.accept(SdkPeerPacket(0, 0, b"one", 1)), [b"one", b"two"])
        self.assertFalse(receiver.pending)

    def test_keepalive_and_acknowledgement_never_enter_business_stream(self):
        for size in (8, 16):
            ping = SdkPeerPacket(0x73, 3, bytes(range(size)), padding=b"\xaa")
            self.assertEqual(self.receiver.accept(ping), [])
            self.assertEqual(self.replies[-1].body, ping.body)
            self.assertEqual(self.replies[-1].padding, ping.padding)
            self.assertEqual(self.receiver.accept(self.replies[-1]), [])
        self.assertEqual(len(self.replies), 2)
        self.assertEqual(self.receiver.accept(SdkPeerPacket(0, 2, sequence=9)), [])
        self.assertEqual(self.receiver.last_acknowledgement, 9)
        for packet in (SdkPeerPacket(0, 1, b"bad"), SdkPeerPacket(0, 2, b"bad"), SdkPeerPacket(0, 5)):
            with self.assertRaises(ProtocolError):
                self.receiver.accept(packet)


if __name__ == "__main__":
    unittest.main()

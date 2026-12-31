import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from remote_protocol import DesktopMessage, ProtocolError
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_data import desktop_status_reply
from remote_sdk_files import RemoteFileReceiver
from remote_sdk_host import SdkDesktopHost
from remote_sdk_protocol import SdkMessage, SdkPeerHello, SdkPeerPacket, SdkPeerStream, SdkSessionData
from test_remote_sdk_session import Capture


def packet(kind, remainder):
    body = struct.pack('<I', 4 + len(remainder)) + remainder
    return DesktopMessage(1, kind, body).encode()


def offer(sender_id, name, size, mode=1):
    return packet(0, struct.pack('<IHHIQ32s', sender_id, 1, mode, 0, size, bytes(32)) + name.encode())


def chunk(receiver_id, sender_id, data):
    return packet(2, struct.pack('<IIHH', receiver_id, sender_id, 1, 0) + data)


class FileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.downloads = Path(self.directory.name) / 'inbox'
        self.receiver = RemoteFileReceiver(self.downloads, allowed=lambda: True)
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.receiver.close)

    def test_file_business_binds_separately_and_reassembles_upload(self):
        registry = SdkBusinessRegistry()
        desktop, files = registry.issue('phone', (0, 7), authorized=True)
        capture, output = Capture(), []
        host = SdkDesktopHost(registry, 'files', capture, output.append, established=True,
                              file_receiver_factory=lambda: self.receiver)
        host.feed_reliable(SdkPeerHello(files.name).stream_frame())
        self.assertTrue(host.file_bound)
        self.assertIsNone(desktop.connection)
        self.assertEqual(output, [])  # File login has no desktop f2/02.
        request = offer(7, '/storage/emulated/0/文档.txt', 6)
        for sequence, data in enumerate((request[:9], request[9:], chunk(1, 7, b'abc'), chunk(1, 7, b'def')), 1):
            wire = SdkSessionData(data).message().encode()
            host.feed_reliable(SdkPeerPacket(0, 0, wire, sequence).stream_frame())
        replies = [DesktopMessage.decode(SdkSessionData.decode(SdkMessage.decode(peer.body)).data)
                   for peer in SdkPeerStream().feed(b''.join(output)) if peer.command == 0]
        self.assertEqual([reply.kind for reply in replies], [1, 3, 3])
        self.assertEqual(struct.unpack('<IIIHHQ', replies[0].body), (24, 7, 1, 1, 1, 0))
        self.assertEqual(struct.unpack_from('<Q', replies[-1].body, 16)[0], 6)
        self.assertEqual((self.downloads / '文档.txt').read_bytes(), b'abcdef')
        self.assertEqual(capture.started, 0)
        host.close()

    def test_no_files_are_created_before_authorization_and_completed_files_never_overwrite(self):
        self.receiver.allowed = lambda: False
        [denial] = self.receiver.feed(offer(1, 'note.txt', 1))
        self.assertEqual(DesktopMessage.decode(denial).body[14:16], bytes(2))
        self.assertFalse(self.downloads.exists())
        self.receiver.allowed = lambda: True
        self.downloads.mkdir()
        target = self.downloads / 'note.txt'
        target.write_bytes(b'original')
        list(self.receiver.feed(offer(1, '../note.txt', 1)))
        list(self.receiver.feed(chunk(1, 1, b'new'[:1])))
        self.assertEqual(target.read_bytes(), b'original')
        self.assertEqual((self.downloads / 'note (1).txt').read_bytes(), b'n')
        self.assertFalse((self.downloads.parent / 'note.txt').exists())

    def test_oversized_chunk_or_wrong_sender_leaves_no_partial_file_on_disconnect(self):
        list(self.receiver.feed(offer(11, 'partial.txt', 2)))
        for bad in (chunk(1, 99, b'x'), chunk(1, 11, b'abc')):
            with self.assertRaises(ProtocolError):
                list(self.receiver.feed(bad))
        self.receiver.close()
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_file_offer_requires_desktop_authorization_and_matches_windows_response(self):
        data = json.dumps({"dateTransEvent": "3001", "dateTransType": "fileNeg",
                           "dateTransMsgBody": {"taskId": 7, "totalFiles": 2, "totalSize": 0,
                                               "isAllPic": False, "isIcon": False, "isSend": 0}}).encode()
        self.assertIsNone(desktop_status_reply(data))
        self.assertEqual(json.loads(desktop_status_reply(data, allow_files=True)),
                         {"dateTransEvent": "3002", "dateTransType": "fileNeg", "isSend": 1000,
                          "dateTransMsgBody": {"taskId": 7, "totalFiles": 0, "totalSize": 0,
                                              "isAllPic": False, "fileSavePath": ""}})

    def test_empty_and_cancelled_files(self):
        [reply] = self.receiver.feed(offer(1, "empty", 0))
        self.assertEqual(DesktopMessage.decode(reply).body[14:16], b'\x01\0')
        self.assertEqual((self.downloads / 'empty').read_bytes(), b'')
        list(self.receiver.feed(offer(2, "cancelled.txt", 3)))
        list(self.receiver.feed(chunk(2, 2, b'x')))
        self.assertEqual(list(self.receiver.feed(packet(4, struct.pack('<IHH', 2, 1, 0)))), [])
        self.assertEqual(list(self.downloads.iterdir()), [self.downloads / 'empty'])

    def test_android_thumbnail_is_acknowledged_without_a_download(self):
        list(self.receiver.feed(offer(1, "preview.jpg", 3, mode=0)))
        [reply] = self.receiver.feed(chunk(1, 1, b'abc'))
        self.assertEqual(struct.unpack_from('<Q', DesktopMessage.decode(reply).body, 16)[0], 3)
        self.assertFalse(self.downloads.exists())
        self.assertEqual(self.receiver.completed, 0)


if __name__ == '__main__':
    unittest.main()

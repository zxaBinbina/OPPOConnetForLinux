import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from remote_protocol import DesktopMessage, ProtocolError
from remote_sdk_backend import SdkReceiverBackend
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
        request = offer(7, '/storage/emulated/0/文档.txt', 6)
        for sequence, data in enumerate((request[:9], request[9:], chunk(1, 7, b'abc'), chunk(1, 7, b'def')), 1):
            wire = SdkSessionData(data).message().encode()
            host.feed_reliable(SdkPeerPacket(0, 0, wire, sequence).stream_frame())
        replies = [DesktopMessage.decode(SdkSessionData.decode(SdkMessage.decode(peer.body)).data)
                   for peer in SdkPeerStream().feed(b''.join(output)) if peer.command == 0]
        self.assertEqual([reply.type_label for reply in replies], ['f2 02', '01 01', '01 03', '01 03'])
        self.assertEqual(struct.unpack('<IIIHHQ', replies[1].body), (24, 7, 1, 1, 1, 0))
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

    def test_receive_batch_tracks_only_committed_files_and_pending_bytes(self):
        receiver = self.receiver
        self.assertTrue(receiver.begin(77, 2, 5))
        list(receiver.feed(offer(6, "preview.jpg", 3, 0) + chunk(1, 6, b"abc")))
        self.assertEqual(receiver.status()["bytes"], 0)
        list(receiver.feed(offer(7, "first", 2) + offer(8, "second", 3)))
        list(receiver.feed(chunk(2, 7, b"ab") + chunk(3, 8, b"c")))
        self.assertTrue(receiver.status()["busy"])
        self.assertEqual(receiver.status()["bytes"], 3)
        self.assertFalse(receiver.begin(78, 1, 4))
        list(receiver.feed(chunk(3, 8, b"de")))
        self.assertEqual(receiver.status()["state"], "done")
        self.assertEqual(receiver.status()["bytes"], 5)
        self.assertFalse(receiver.cancel(receiver.status()["token"]))
        self.assertEqual((self.downloads / "second").read_bytes(), b"cde")

    def test_cancel_one_direction_and_ignore_late_chunks_and_stale_task(self):
        backend = SdkReceiverBackend(Capture, downloads=self.downloads)
        receiver = self.receiver
        data_channel = Mock(pending={}, max_pending=128)
        channels = {4: data_channel, 7: Mock(file_receiver=receiver)}
        backend._business = channels.get
        backend.request_pending = True
        backend.direct = Mock(active=True)
        def announce(task, **options):
            body = {"taskId": task, **options}
            return backend._data_reply(json.dumps({"dateTransEvent": "3001", "dateTransType": "fileNeg",
                                                  "dateTransMsgBody": body}).encode())
        self.assertIsNone(announce(111, totalFiles=2, totalSize=4, isSend=True))
        self.assertFalse(backend.incoming_status())
        ack = announce(111, totalFiles=2, totalSize=4, isSend=0)
        self.assertEqual(json.loads(ack)["isSend"], 1000)
        list(receiver.feed(offer(7, "one", 2) + offer(8, "two", 2)))
        list(receiver.feed(chunk(1, 7, b"a")))
        outbound = Path(self.directory.name) / "out.txt"
        outbound.write_text("sent independently")
        backend.offer_files([str(outbound)])
        self.addCleanup(backend.sender.close)
        token = backend.incoming_status()["token"]
        self.assertFalse(backend.cancel_receive("expired"))
        self.assertTrue(backend.cancel_receive(token))
        self.assertEqual(backend.incoming_status()["bytes"], 1)
        self.assertTrue(backend.sender.busy)
        self.assertEqual(list(self.downloads.iterdir()), [])
        self.assertEqual(list(receiver.feed(chunk(1, 7, b"b"))), [])
        backend._drain_data()
        notice = json.loads(data_channel.send_data.call_args.args[0])
        self.assertEqual(notice["dateTransEvent"], "2001")
        self.assertEqual(notice["dateTransMsgBody"], {"action": "cancelReceive", "taskId": 111})
        for sender in (7, 8):
            self.assertEqual(receiver.resume_pending(), packet(4, struct.pack("<IHH", sender, 1, 0)))
        self.assertIsNone(receiver.resume_pending())
        self.assertTrue(announce(112, totalFiles=1, totalSize=4, isSend=0))
        list(receiver.feed(offer(9, "new", 4)))
        self.assertFalse(backend.cancel_receive(token))
        announce(111, action="androidSendCancel")
        self.assertTrue(backend.incoming_status()["busy"])
        announce(112, action="androidSendFail")
        self.assertEqual(backend.incoming_status()["state"], "failed")
        self.assertFalse(receiver.incoming)
        self.assertEqual(list(self.downloads.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
